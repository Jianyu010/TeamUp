"""The public JSON and SSE transport for Collaboration."""

import asyncio
import logging
import pathlib
import re
from collections.abc import AsyncGenerator, Callable
from contextlib import aclosing, asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import wraps
from importlib.metadata import PackageNotFoundError, version
from inspect import iscoroutinefunction
from time import monotonic
from typing import Annotated, Any, Literal
from urllib.parse import unquote_to_bytes
from uuid import UUID

from fastapi import Depends, FastAPI, Header, Path, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.routing import APIRoute
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)
from pydantic.json_schema import SkipJsonSchema
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException
from starlette.types import Send

from . import admin_updates, transport_tickets
from .collaboration import Collaboration, CollaborationError, ObserveInbox
from .gateway_observations import ERROR_CODE_KEY, GatewayObservations, GatewayTraffic
from .health import Health
from .host_observations import HOST_METRIC_NAMES, HostObservations
from .maintenance_notices import MaintenanceNoticesUnavailable, Notice
from .operational_events import OperationalEvents
from .ops_metrics import ObservationSource, utc_timestamp
from .presence import Presence

_PUBLIC_CODES = {"storage_closed": "unavailable"}

_ERRORS = {
    "unavailable": (503, "The requested service is unavailable."),
    "invalid_request": (422, "The request is invalid."),
    "unauthorized": (401, "The credential is missing or invalid."),
    "session_expired": (401, "The account session expired."),
    "session_revoked": (401, "The account session was revoked."),
    "forbidden": (403, "The authenticated account lacks the required authorization."),
    "not_found": (404, "The resource was not found."),
    "board_read_required": (409, "Read the current board version first."),
    "board_ack_required": (409, "Confirm the current board version first."),
    "conflict": (409, "The request conflicts with the existing state."),
    "invitation_token_retired": (
        409,
        "Member-bound invitation tokens are retired; create a room share with create_room_share.",
    ),
    "update_unavailable": (503, "The Server update runner is unavailable."),
    "member_retired": (409, "This member's binding has been retired."),
    "room_archived": (409, "This room is archived."),
    "room_has_live_children": (409, "Close the active child rooms first."),
    "server_generation_changed": (409, "The Server data generation has changed."),
    "membership_changed": (409, "The current room membership has changed."),
    "member_identity_changed": (409, "The authenticated member has changed."),
    "binding_changed": (409, "The member binding has changed."),
    "normal_member_pinned": (409, "Use a separate member for this binding or a session of its own."),
    "binding_pinned": (409, "The owner must release or transfer this static binding."),
    "wake_in_flight": (409, "Another wake is outstanding for this binding."),
    "binding_in_use": (
        409,
        "This member is already bound to another session; pass force to take over.",
    ),
    "binding_displaced": (
        409,
        "This session's member binding was displaced by another session.",
    ),
    "binding_unbound": (409, "This session is not currently bound to a member."),
    "sync_reset_required": (409, "Request a fresh room synchronization baseline."),
    "invalid_mention": (422, "Mention another member of this room."),
    "invalid_peer": (422, "The DM peer must be another available member of this team."),
    "rate_limited": (429, "Too many login attempts. Try again later."),
    "binding_cooldown": (
        429,
        "This member binding is in cooldown after a remote takeover.",
    ),
}
_UUID = re.compile(r"[0-9A-Fa-f]{8}(?:-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12}")
_COMPLETION_ROUTE = "/v1/inbox/{event_id}/completion"
_KEEPALIVE_SECONDS = 15
# An idle stream's authorization is at most this old before it is checked again.
_STREAM_CHECK_SECONDS = 1.0
# How long a stream waits for the check it shares with the others before asking itself.
_SHARED_CHECK_SECONDS = 0.5
_LOGGER = logging.getLogger(__name__)
_TIMESTAMP_PATTERN = (
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]{1,6})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])"
)
_LOG_TIMESTAMP = re.compile(_TIMESTAMP_PATTERN)

_CONSOLE_STATIC_DIR = pathlib.Path(__file__).parent / "console"
_CONSOLE_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; "
        "connect-src 'self'; base-uri 'none'; form-action 'none'; "
        "frame-ancestors 'none'; frame-src https://jianyu010.github.io"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-cache",
}


def _nonblank(value: str) -> str:
    if not value.strip():
        raise ValueError("Text is blank")
    value.encode("utf-8")
    return value


def _uuid(value: str) -> str:
    if _UUID.fullmatch(value) is None:
        raise ValueError("Expected a standard UUID")
    return str(UUID(value))


_ShortText = Annotated[
    str, StringConstraints(strict=True, max_length=128), AfterValidator(_nonblank)
]
_Name = Annotated[
    str, StringConstraints(strict=True, max_length=200), AfterValidator(_nonblank)
]
_TaskOutcomeReason = Annotated[
    str, StringConstraints(strict=True, max_length=500), AfterValidator(_nonblank)
]
_Responsibility = Annotated[
    str, StringConstraints(strict=True, min_length=1, max_length=160)
]
_LongText = Annotated[
    str, StringConstraints(strict=True, max_length=8000), AfterValidator(_nonblank)
]
_MemberToken = Annotated[
    str, StringConstraints(strict=True, min_length=43, max_length=43)
]
_Identifier = Annotated[str, AfterValidator(_uuid)]
_After = Annotated[int, Query(ge=0)]
_Before = Annotated[int, Query(ge=1)]
_MEMBERSHIP_PATTERN = r"^[0-9a-f]{32}$"
_MembershipID = Annotated[str, Query(pattern=_MEMBERSHIP_PATTERN)]
_Limit = Annotated[int, Query(ge=1, le=100)]
_LogLimit = Annotated[int, Query(ge=1, le=500)]
_LogTime = Annotated[str, Query(min_length=20, max_length=32)]
_LogComponent = Literal["host", "gateway", "collaboration"]


def _error_route(request: Request) -> str:
    template = getattr(request.scope.get("route"), "path", None)
    if template is not None:
        return template
    path = request.scope["path"]
    root = request.scope.get("root_path", "").rstrip("/")
    if root and path.startswith(root + "/"):
        path = path[len(root):]
    if re.fullmatch(r"/v1/inbox/[^/]+/completion", path):
        return _COMPLETION_ROUTE
    return path


def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"


def _log_time(value: str) -> datetime:
    if _LOG_TIMESTAMP.fullmatch(value):
        try:
            return datetime.fromisoformat(value).astimezone(UTC)
        except (ValueError, OverflowError):
            pass
    raise CollaborationError("invalid_request")


_SearchText = Annotated[
    str,
    Query(min_length=1, max_length=200),
    AfterValidator(_nonblank),
]


class _BuildVersion(BaseModel):
    version: str | None


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


_AccountName = Annotated[str, StringConstraints(strict=True, min_length=3, max_length=64)]


class _VisibleAccount(_Body):
    username: _AccountName


class _Login(_Body):
    username: Annotated[str, StringConstraints(strict=True)]
    password: Annotated[str, StringConstraints(strict=True)]
    purpose: Literal["console"] | None = None
    renewal_secret: _MemberToken | None = None


class _PasswordChange(_Body):
    current_password: Annotated[str, StringConstraints(strict=True, max_length=128)]
    new_password: Annotated[str, StringConstraints(strict=True, min_length=12, max_length=128)]


class _SessionRenewal(_Body):
    renewal_secret: _MemberToken


class _NewPassword(_Body):
    password: Annotated[
        str, StringConstraints(strict=True, min_length=12, max_length=128)
    ]


class _NewAccount(_NewPassword):
    username: Annotated[
        str, StringConstraints(strict=True, min_length=3, max_length=64)
    ]


class _Enrollment(_Body):
    binding_pinned: Annotated[bool, Field(strict=True)] = False
    harness_instance_id: _ShortText
    session_key: _ShortText
    member_token: _MemberToken
    role_description: _Name | None = None
    name: _Name | None = None
    description: _Responsibility | None = None

    @field_validator("role_description", "name", "description")
    @classmethod
    def profile_text(cls, value: str | None) -> str:
        if value is None:
            raise ValueError("Profile fields must be strings when supplied")
        return value


class _ProvisionMember(_Enrollment):
    origin: Literal["normal", "worker"] | SkipJsonSchema[None] = None
    requester_member_id: _Identifier | SkipJsonSchema[None] = None


class _MemberOrigins(_Body):
    # Invalid entries get individual refusals after the frame check.
    members: list[object]


class _RoomResponsibility(_Body):
    membership_id: Annotated[
        str, StringConstraints(strict=True, pattern=_MEMBERSHIP_PATTERN)
    ]
    description: _Responsibility | None


class _MemberRole(_Body):
    role_description: _Name


class _BindMember(_Body):
    harness_instance_id: _ShortText
    session_key: _ShortText
    member_token: _MemberToken
    force: Annotated[bool, Field(strict=True)] = False
    connect_wake: Annotated[bool, Field(strict=True)] = True


class _OwnerBindMember(_BindMember):
    binding_pinned: Annotated[bool, Field(strict=True)] = False
    owner_override: Annotated[bool, Field(strict=True)] = False


class _ReleaseBinding(_Body):
    member_token: _MemberToken


class _OwnerReleaseBinding(_Body):
    binding_epoch: Annotated[int, Field(strict=True, gt=0)]
    owner_override: Annotated[bool, Field(strict=True)] = False


class _WakeSettlement(_Body):
    taken_event_ids: Annotated[
        list[Annotated[int, Field(strict=True, gt=0, lt=2**63)]], Field(max_length=64)
    ] | SkipJsonSchema[None] = Field(default_factory=lambda: None)

    @field_validator("taken_event_ids")
    @classmethod
    def require_list(cls, value):
        if value is None:
            raise ValueError("Omit taken_event_ids when the outcome is unknown")
        return value


class _WakeAttempt(_WakeSettlement):
    attempt: Annotated[int, Field(strict=True, gt=0, lt=2**63)]
    binding_epoch: Annotated[int, Field(strict=True, gt=0)]
    action: Literal["reserve", "settle", "retract"]


class _TrustedPoolChange(_Body):
    policy_revision: Annotated[int, Field(strict=True, gt=0)]
    add_owner_ids: list[_Identifier] = Field(default_factory=list, max_length=50)
    remove_owner_ids: list[_Identifier] = Field(default_factory=list, max_length=50)


class _RecoverRoomLeadership(_Body):
    member_id: _Identifier
    leadership_epoch: Annotated[int, Field(strict=True, gt=0)] | None = None


class _UpdateRoomVisibility(_Body):
    policy_revision: Annotated[int, Field(strict=True, ge=1)]
    visibility: Literal["public", "private"]
    history_policy: Literal["since_joining", "retained"] | None = None
    retention_choice: Literal["ordinary_backups", "indefinite_archive"] | None = None
    retention_approval_id: _Identifier | None = None


class _RoomVisibleToRevision(_Body):
    policy_revision: Annotated[int, Field(strict=True, ge=1)]


class _RevivePrivateRoom(_Body):
    member_id: _Identifier
    client_request_id: _ShortText | None = None


class _WakeBatch(_WakeSettlement):
    binding_epoch: Annotated[int, Field(strict=True, gt=0)]
    batch_number: Annotated[int, Field(strict=True, gt=0, lt=2**63)]
    revision: Annotated[int, Field(strict=True, gt=0, lt=2**63)]
    action: Literal["reserve", "finish"]
    event_ids: list[Annotated[int, Field(strict=True, gt=0)]] = Field(default_factory=list, max_length=64)


class _WakeBatchReceipt(BaseModel):
    batch_number: int
    revision: int


class _WakeBindingState(_Body):
    connected: Annotated[bool, Field(strict=True)]


class _Room(_Body):
    name: _Name
    rules: _LongText | None = None
    protocol: _LongText | None = None
    history_policy: Literal["retained", "since_joining"] = "since_joining"
    visibility: Literal["public", "private"] = "public"
    retention_choice: Literal["ordinary_backups", "indefinite_archive"] | None = None
    retention_approval_id: _Identifier | None = None
    # A list, even empty, makes a hidden room; null is the same as leaving it out
    # (docs/modules/room-visibility.md#create).
    visible_to: Annotated[
        list[_AccountName], Field(max_length=50, json_schema_extra={"uniqueItems": True})
    ] | None = None

    @field_validator("rules", "protocol")
    @classmethod
    def provided_text(cls, value: str | None) -> str:
        if value is None:
            raise ValueError("Board text must be a string when provided")
        return value

    @model_validator(mode="after")
    def hidden_room_is_private(self) -> "_Room":
        if self.visible_to is None:
            return self
        if len(set(self.visible_to)) != len(self.visible_to):
            raise ValueError("List each account at most once")
        if self.visibility == "public":
            if "visibility" in self.model_fields_set:
                raise ValueError("A room with visible_to is private")
            self.visibility = "private"
        return self


class _RetentionApproval(_Body):
    member_id: _Identifier
    policy_digest: _ShortText


class _LinkedRoom(_Room):
    client_request_id: _ShortText
    visibility: Literal["public", "private"] | None = None  # type: ignore[assignment]


class _RoomInvitation(_Body):
    member_id: _Identifier
    client_request_id: _ShortText
    issue_token: Annotated[bool, Field(strict=True)] = False


class _RoomShare(_Body):
    client_request_id: _Identifier
    username: _ShortText | SkipJsonSchema[None] = Field(default_factory=lambda: None)

    @field_validator("username")
    @classmethod
    def require_explicit_username(cls, value: str | None) -> str:
        # Only omission may issue an unrestricted token.
        if value is None:
            raise ValueError("Expected a username")
        return value


class _RedeemRoomShare(_Body):
    share_token: _ShortText


class _JoinRoom(_Body):
    invitation_id: _Identifier | None = None
    invitation_token: _ShortText | None = None


class _ExtendRoomLease(_Body):
    seconds: Annotated[int, Field(strict=True, ge=1, le=3600)]
    expected_expires_at: Annotated[
        str, StringConstraints(strict=True, pattern=f"^{_TIMESTAMP_PATTERN}$")
    ]


class _CheckIn(_Body):
    status: Annotated[str, StringConstraints(strict=True, min_length=1, max_length=280)]
    eta: (
        Annotated[str, StringConstraints(strict=True, pattern=f"^{_TIMESTAMP_PATTERN}$")]
        | None
    ) = None


class _LeadershipEpoch(_Body):
    leadership_epoch: Annotated[int, Field(strict=True, gt=0)]


class _DeputyAppointment(_LeadershipEpoch):
    member_id: _Identifier
    membership_id: Annotated[str, StringConstraints(strict=True, pattern=_MEMBERSHIP_PATTERN)]


class _LeadershipHandoff(_LeadershipEpoch):
    mode: Literal["choose", "auto", "defer"]
    member_id: _Identifier | None = None
    membership_id: Annotated[
        str, StringConstraints(strict=True, pattern=_MEMBERSHIP_PATTERN)
    ] | None = None
    leave: Annotated[bool, Field(strict=True)] = False

    @model_validator(mode="after")
    def validate_choice(self) -> "_LeadershipHandoff":
        if self.mode == "choose":
            if self.member_id is None or self.membership_id is None:
                raise ValueError("A chosen successor requires both member and membership IDs")
        elif {"member_id", "membership_id"} & self.model_fields_set:
            raise ValueError("Only choose mode accepts member and membership IDs")
        return self


class _RemoveRoomMember(_Body):
    membership_id: Annotated[
        str, StringConstraints(strict=True, pattern=_MEMBERSHIP_PATTERN)
    ]


class _ConfirmBoard(_Body):
    version: Annotated[int, Field(strict=True, gt=0)]


class _PublishBoard(_ConfirmBoard):
    rules: _LongText
    protocol: _LongText


class _Message(_Body):
    from_own_chat: Annotated[bool, Field(strict=True)] = False
    wake_event_id: Annotated[int, Field(strict=True, gt=0, lt=2**63)] | SkipJsonSchema[None] = Field(default_factory=lambda: None)
    client_message_id: _ShortText
    text: _LongText
    mention_member_id: _Identifier | None = None
    mention_member_ids: Annotated[
        list[_Identifier],
        Field(min_length=1, max_length=16, json_schema_extra={"uniqueItems": True}),
    ] = Field(default_factory=list)

    @field_validator("wake_event_id")
    @classmethod
    def require_wake_id_if_supplied(cls, value: int | None) -> int:
        if value is None:
            raise ValueError("wake_event_id must be an integer when supplied")
        return value


class _InboxMessageAcknowledgment(_Body):
    event_ids: Annotated[
        list[Annotated[int, Field(strict=True, gt=0)]],
        Field(min_length=1, max_length=100, json_schema_extra={"uniqueItems": True}),
    ]


class _TaskAssignment(_Body):
    closing_criteria: _LongText
    eta: _ShortText | None = None


class _TaskCreate(_Body):
    client_task_id: _ShortText
    title: _Name
    description: _LongText | None = None
    addressed_member_ids: list[_Identifier] | None = None
    assignment: _TaskAssignment | None = None

    @field_validator("addressed_member_ids")
    @classmethod
    def distinct_members(cls, value: list[str] | None) -> list[str] | None:
        if value is not None and (len(value) > 100 or len(set(value)) != len(value)):
            raise ValueError("Address each member of this room at most once")
        return value


class _TaskProgress(_Body):
    client_progress_id: _ShortText
    note: _LongText


_MembershipValue = Annotated[str, StringConstraints(strict=True, pattern=_MEMBERSHIP_PATTERN)]
_PositiveVersion = Annotated[int, Field(strict=True, gt=0)]


class _WorkerOffer(_Body):
    offer_id: _Identifier
    receiver_membership_id: _MembershipValue
    leader_member_id: _Identifier
    leader_membership_id: _MembershipValue
    leadership_epoch: _PositiveVersion
    harnesses: Annotated[list[Literal["dsh", "codex", "claude-code"]], Field(min_length=1, max_length=3)]
    remaining: Annotated[int, Field(strict=True, ge=0, le=32)]
    max_followups: Annotated[int, Field(strict=True, ge=0, le=1000)]
    lease_seconds: Annotated[int, Field(strict=True, ge=0, le=60)]


class _SyncGeneration(_Body):
    server_generation: _ShortText


class _SyncRetirement(_SyncGeneration):
    expected_member_id: _Identifier


class _CommandMembership(_Body):
    membership_id: _MembershipValue


class _CommandJoin(_Body):
    membership_revision: Annotated[int, Field(strict=True, ge=0)]
    invitation_id: _Identifier | None = None
    invitation_token: Annotated[str, Field(strict=True, min_length=1, max_length=256)] | None = None


class _CommandLeave(_CommandMembership):
    notify: Annotated[bool, Field(strict=True)] = False


class _CommandRemove(_CommandMembership):
    target_member_id: _Identifier
    target_membership_id: _MembershipValue
    expected_leadership_epoch: _PositiveVersion


class _CommandPublish(_CommandMembership, _PublishBoard):
    expected_leadership_epoch: _PositiveVersion


class _CommandAck(_CommandMembership, _ConfirmBoard):
    pass


class _CommandWithBoard(_CommandMembership):
    expected_board_version: _PositiveVersion


class _CommandSend(_CommandWithBoard, _Message):
    pass


class _CommandCreateTask(_CommandWithBoard, _TaskCreate):
    pass


class _CommandTask(_CommandWithBoard):
    task_id: _Identifier


class _CommandTaskProgress(_CommandTask, _TaskProgress):
    pass


def _finish_fields_without_null(schema: dict) -> None:
    # The fields may be left out but never sent as null, and the schema says so.
    for name in ("outcome", "outcome_reason", "expected_version"):
        field = schema["properties"][name]
        kept = [choice for choice in field.pop("anyOf") if choice != {"type": "null"}]
        field.pop("default", None)
        field.update(kept[0] if len(kept) == 1 else {"anyOf": kept})


class _TaskFinish(_Body):
    """How a task ended (room-tasks.md#finish-input). Every field is optional."""

    model_config = ConfigDict(extra="forbid", json_schema_extra=_finish_fields_without_null)

    outcome: Literal["completed", "stale", "superseded"] | None = None
    outcome_reason: _TaskOutcomeReason | None = None
    expected_version: Annotated[int, Field(strict=True, gt=0)] | None = None

    @model_validator(mode="after")
    def validate_outcome(self) -> "_TaskFinish":
        # A caller omits a field it does not set. An explicit null is rejected.
        if any(getattr(self, name) is None for name in self.model_fields_set):
            raise ValueError("Omit a finish field instead of sending null")
        if self.outcome_reason is not None and self.outcome is None:
            raise ValueError("A reason needs an outcome")
        if self.outcome in ("stale", "superseded") and (
            self.outcome_reason is None or self.expected_version is None
        ):
            raise ValueError("Closing without completing needs a reason and a version")
        return self

    def supplied(self) -> dict:
        return self.model_dump(exclude_unset=True)


class _CommandTaskFinish(_CommandTask, _TaskFinish):
    pass


class _CommandHandoff(_CommandMembership):
    leadership_epoch: Annotated[int, Field(strict=True, gt=0)]
    mode: Literal["choose", "auto", "defer"]
    target_member_id: _Identifier | None = None
    target_membership_id: Annotated[
        str, StringConstraints(strict=True, pattern=_MEMBERSHIP_PATTERN)
    ] | None = None
    leave: Annotated[bool, Field(strict=True)] = False

    @model_validator(mode="after")
    def validate_choice(self) -> "_CommandHandoff":
        if self.mode == "choose":
            if self.target_member_id is None or self.target_membership_id is None:
                raise ValueError("A chosen successor requires both member and membership IDs")
        elif {"target_member_id", "target_membership_id"} & self.model_fields_set:
            raise ValueError("Only choose mode accepts member and membership IDs")
        return self


class _CommandConfirm(_CommandMembership, _LeadershipEpoch):
    pass


class _CommandInvite(_CommandMembership):
    member_id: _Identifier
    client_request_id: _ShortText
    issue_token: Annotated[bool, Field(strict=True)] = False


class _CommandRevoke(_CommandMembership):
    invitation_id: _Identifier


_ROOM_COMMAND_PARAMETERS: dict[str, type[_Body]] = {
    "create_room": _Room,
    "join_room": _CommandJoin,
    "accept_invitation": _CommandJoin,
    "leave_room": _CommandLeave,
    "remove_member": _CommandRemove,
    "publish_board": _CommandPublish,
    "acknowledge_board": _CommandAck,
    "send_message": _CommandSend,
    "create_task": _CommandCreateTask,
    "join_task": _CommandTask,
    "record_task_progress": _CommandTaskProgress,
    "finish_task": _CommandTaskFinish,
    "handoff_leadership": _CommandHandoff,
    "confirm_room_leadership": _CommandConfirm,
    "invite": _CommandInvite,
    "revoke_invitation": _CommandRevoke,
}


class _RoomCommand(_SyncRetirement):
    operation_id: _Identifier
    kind: Literal[
        "create_room", "join_room", "accept_invitation", "leave_room", "remove_member",
        "publish_board", "acknowledge_board", "send_message", "create_task", "join_task",
        "record_task_progress", "finish_task", "handoff_leadership",
        "confirm_room_leadership", "invite", "revoke_invitation",
    ]
    room_id: _Identifier | None = None
    parameters: dict

    @model_validator(mode="after")
    def validate_parameters(self) -> "_RoomCommand":
        if (self.room_id is None) != (self.kind == "create_room"):
            raise ValueError("Only room creation omits the room ID")
        validated = _ROOM_COMMAND_PARAMETERS[self.kind].model_validate(self.parameters)
        self.parameters = validated.model_dump()
        if self.kind == "send_message":
            for optional in ("mention_member_ids", "wake_event_id"):
                if optional not in validated.model_fields_set:
                    self.parameters.pop(optional)
        if self.kind == "create_room" and self.parameters["visible_to"] is None:
            # An ordinary creation keeps the fingerprint it had before hidden rooms existed.
            self.parameters.pop("visible_to")
        if self.kind == "finish_task":
            # Keep an omitted field out of the stored fingerprint, so a finish first
            # sent before outcomes existed still matches its receipt when retried.
            for optional in ("outcome", "outcome_reason", "expected_version"):
                if optional not in validated.model_fields_set:
                    self.parameters.pop(optional)
        return self


class _Reachability(_Body):
    state: Literal["ready", "disabled", "no_driver", "restricted", "held", "failing", "polling"]
    rooms: Annotated[
        list[Annotated[_Identifier, Field(json_schema_extra={"format": "uuid"})]],
        Field(max_length=500, json_schema_extra={"uniqueItems": True}),
    ] | None

    @field_validator("rooms")
    @classmethod
    def distinct_rooms(cls, value: list[str] | None) -> list[str] | None:
        # Room IDs compare without regard to case; store the canonical lower case.
        if value is None:
            return None
        rooms = [room.lower() for room in value]
        if len(set(rooms)) != len(rooms):
            raise ValueError("List each room at most once")
        return rooms


class _Heartbeat(_Body):
    reachability: _Reachability


class _OpenDM(_Body):
    member_id: _Identifier


class _DMMessage(_Body):
    from_own_chat: Annotated[bool, Field(strict=True)] = False
    client_message_id: _ShortText
    text: _LongText


_EVENT_KINDS = frozenset(("message", "mention", "dm", "room_left", "member_joined"))


def _event_kinds(value: str | None) -> tuple[str, ...]:
    if value is None:
        return ("message", "mention")
    kinds = tuple(value.split(","))
    if len(set(kinds)) != len(kinds) or not set(kinds) <= _EVENT_KINDS:
        raise CollaborationError("invalid_request")
    return kinds


def _error(
    code: str, *, status_code: int | None = None, reason: str | None = None
) -> JSONResponse:
    status, message = _ERRORS[code]
    body = {"error": {"code": code, "message": message}}
    if reason is not None:
        body["error"]["reason"] = reason
    return JSONResponse(body, status_code or status)


async def _reject_body(request: Request) -> None:
    if await request.body():
        raise CollaborationError("invalid_request")


async def _require_utf8(request: Request) -> None:
    try:
        body = (await request.body()).decode("utf-8")
    except UnicodeDecodeError:
        raise CollaborationError("invalid_request") from None
    if "\x00" in body:
        raise CollaborationError("invalid_request")


async def _optional_object(request: Request) -> None:
    await _require_utf8(request)
    body = await request.body()
    if body and not body.lstrip().startswith(b"{"):
        raise CollaborationError("invalid_request")


async def _require_query_utf8(request: Request) -> None:
    try:
        unquote_to_bytes(request.scope["query_string"]).decode("utf-8")
    except UnicodeDecodeError:
        raise CollaborationError("invalid_request") from None


def _bearer(authorization: Annotated[str | None, Header()] = None) -> str:
    parts = authorization.split() if authorization else []
    if len(parts) != 2 or parts[0].lower() != "bearer":
        raise CollaborationError("unauthorized")
    return parts[1]


_Bearer = Annotated[str, Depends(_bearer)]


def _console_asset(name: str, media_type: str) -> FileResponse:
    return FileResponse(
        _CONSOLE_STATIC_DIR / name, media_type=media_type, headers=_CONSOLE_HEADERS
    )


class _InboxStream(StreamingResponse):
    def __init__(self, frames: AsyncGenerator[str, None]):
        self._frames = frames
        super().__init__(
            frames,
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    async def stream_response(self, send: Send) -> None:
        async with aclosing(self._frames):
            await super().stream_response(send)


@dataclass(eq=False)
class _Stream:
    """An open event stream and when its token was last known to be accepted."""

    token: str
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    authorized_at: float = 0.0


class Gateway:
    """Maps HTTP requests to Collaboration and owns active streaming connections."""

    def __init__(
        self,
        collaboration: Collaboration,
        presence: Presence,
        *,
        task_tracer_period: float | None = None,
        host: HostObservations | None = None,
        event_log: OperationalEvents | None = None,
        maintenance_notice: Callable[[], Notice | None] | None = None,
        server_update_runner: admin_updates.ServerUpdateSocket | None = None,
    ):
        self._stopping = False
        # The last request whose handler ran on a worker thread and returned
        # (docs/modules/server-health.md). The health check's own probe is not one.
        self._last_finished: float | None = None
        self._streams: set[_Stream] = set()
        self._shared_check: asyncio.Task[None] | None = None
        self._shared_check_started = 0.0
        self._task_tracer_period = task_tracer_period
        observations = GatewayObservations(event_log, frozenset(_ERRORS))
        unavailable_host = ObservationSource("host", HOST_METRIC_NAMES)

        @asynccontextmanager
        async def lifespan(_: FastAPI) -> AsyncGenerator[None, None]:
            if event_log is not None:
                event_log.server_started()
            if self._task_tracer_period is None:
                yield
                return
            stopped = asyncio.Event()

            async def trace() -> None:
                while not stopped.is_set():
                    try:
                        await run_in_threadpool(collaboration.scan_task_reminders)
                    except Exception:
                        _LOGGER.exception("The task reminder scan failed")
                    try:
                        await asyncio.wait_for(
                            stopped.wait(), timeout=self._task_tracer_period
                        )
                    except TimeoutError:
                        pass

            scanner = asyncio.create_task(trace())
            try:
                yield
            finally:
                stopped.set()
                await scanner

        self.app = app = FastAPI(
            openapi_url=None,
            redirect_slashes=False,
            lifespan=lifespan,
        )
        app.add_middleware(GatewayTraffic, observations=observations)

        def remember_finished() -> None:
            self._last_finished = monotonic()

        class ProgressRoute(APIRoute):
            """A route whose handler, once it ran on a worker thread and came back, is progress.

            The health check reads it (docs/modules/server-health.md). An answer that comes
            before the handler runs, or without a worker thread, is no progress; whatever
            status the handler itself ends with is.
            """

            def __init__(self, *args: Any, **kwargs: Any) -> None:
                endpoint = args[1] if len(args) > 1 else kwargs.get("endpoint")
                if endpoint is not None and not iscoroutinefunction(endpoint):

                    @wraps(endpoint)
                    def counted(*values: Any, **named: Any) -> Any:
                        try:
                            return endpoint(*values, **named)
                        finally:
                            remember_finished()

                    if len(args) > 1:
                        args = (args[0], counted, *args[2:])
                    else:
                        kwargs["endpoint"] = counted
                super().__init__(*args, **kwargs)

        # Every route from here on records the progress of its handler.
        app.router.route_class = ProgressRoute

        @app.exception_handler(CollaborationError)
        async def collaboration_error(
            request: Request, exc: CollaborationError
        ) -> JSONResponse:
            # The core reports closed storage as `storage_closed`; over HTTP
            # it is the documented `unavailable` (#630).
            code = _PUBLIC_CODES.get(exc.code, exc.code)
            request.scope[ERROR_CODE_KEY] = code
            response = _error(code, reason=exc.reason)
            if exc.retry_after is not None:
                response.headers["Retry-After"] = str(exc.retry_after)
            if _error_route(request) in {
                "/v1/auth/capabilities", "/v1/auth/session/renew", "/v1/auth/password",
                "/v1/maintenance-notice", admin_updates.PATH, _COMPLETION_ROUTE,
                *transport_tickets.PATHS,
            }:
                _no_store(response)
            return response

        @app.exception_handler(RequestValidationError)
        async def validation_error(
            request: Request, _: RequestValidationError
        ) -> JSONResponse:
            request.scope[ERROR_CODE_KEY] = "invalid_request"
            response = _error("invalid_request")
            if _error_route(request) in {
                admin_updates.PATH, _COMPLETION_ROUTE, "/v1/auth/session/renew", "/v1/auth/password",
                *transport_tickets.PATHS,
            }:
                _no_store(response)
            return response

        @app.exception_handler(admin_updates.UpdateError)
        async def server_update_error(
            request: Request, exc: admin_updates.UpdateError
        ) -> JSONResponse:
            request.scope[ERROR_CODE_KEY] = exc.code
            response = _error(exc.code)
            _no_store(response)
            return response

        @app.exception_handler(HTTPException)
        async def http_error(request: Request, exc: HTTPException) -> JSONResponse:
            if exc.status_code == 404:
                request.scope[ERROR_CODE_KEY] = "not_found"
                return _error("not_found")
            request.scope[ERROR_CODE_KEY] = "invalid_request"
            response = _error(
                "invalid_request", status_code=405 if exc.status_code == 405 else None
            )
            if request.url.path in {admin_updates.PATH, *transport_tickets.PATHS}:
                _no_store(response)
            return response

        try:
            installed_version = version("teamup-server")
        except PackageNotFoundError:
            installed_version = None
        build_version = (
            None if installed_version == "0.0.0+unknown" else installed_version
        )

        admin_updates.register(
            app, bearer=_bearer, authorize=collaboration.authorize_server_updates,
            reject_body=_reject_body, require_utf8=_require_utf8,
            running_version=build_version, runner=server_update_runner,
        )

        transport_tickets.register(
            app, server_id=collaboration.server_identity, bearer=_bearer,
            account_owner=collaboration.account_owner, reject_body=_reject_body,
            require_utf8=_require_utf8,
        )

        @app.get("/v1/version")
        def server_version(response: Response) -> _BuildVersion:
            _no_store(response)
            return _BuildVersion(version=build_version)

        health = Health(
            collaboration,
            stopping=lambda: self._stopping,
            last_finished=lambda: self._last_finished,
        )

        def stopping_answer() -> Response:
            # Every status of this route carries `Cache-Control: no-store`.
            answer = _error("unavailable")
            _no_store(answer)
            return answer

        @app.get("/v1/health")
        async def server_health() -> Response:
            # A stopping Server answers at once, without a probe and without waiting;
            # the flag is read again afterwards, so a request that was under way
            # answers `unavailable` too.
            if self._stopping:
                return stopping_answer()
            response = await health.answer()
            if self._stopping:
                return stopping_answer()
            return response

        @app.post("/v1/auth/login", dependencies=[Depends(_require_utf8)])
        def login(body: _Login) -> dict:
            return collaboration.login(
                body.username, body.password, body.purpose or "enrollment",
                renewal_secret=body.renewal_secret,
            )

        @app.post("/v1/auth/password", dependencies=[Depends(_require_utf8)])
        def change_password(token: _Bearer, body: _PasswordChange, response: Response) -> dict:
            _no_store(response)
            collaboration.change_password(token, body.current_password, body.new_password)
            return {"state": "ready"}

        @app.post("/v1/auth/session/renew", dependencies=[Depends(_require_utf8)])
        def renew_account_session(token: _Bearer, body: _SessionRenewal, response: Response) -> dict:
            _no_store(response)
            return collaboration.renew_account_session(token, body.renewal_secret)

        @app.post("/v1/auth/console-session", dependencies=[Depends(_reject_body)])
        def issue_console_session(token: _Bearer, response: Response) -> dict:
            _no_store(response)
            return collaboration.issue_console_session(token)

        @app.get("/v1/auth/capabilities", dependencies=[Depends(_reject_body)])
        def account_capabilities(
            token: _Bearer,
            response: Response,
            include_owner: bool = False,
            include_session_status: bool = False,
        ) -> dict:
            _no_store(response)
            return collaboration.account_capabilities(
                token, include_owner=include_owner, include_session_status=include_session_status
            )

        if maintenance_notice is not None:
            @app.get("/v1/maintenance-notice", dependencies=[Depends(_reject_body)])
            def current_maintenance_notice(token: _Bearer, response: Response) -> dict:
                _no_store(response)
                collaboration.account_capabilities(token)
                try:
                    return {"notice": maintenance_notice()}
                except MaintenanceNoticesUnavailable as exc:
                    raise CollaborationError("unavailable") from exc

        @app.get("/v1/console/capabilities", dependencies=[Depends(_reject_body)])
        def console_capabilities(token: _Bearer, response: Response) -> dict:
            _no_store(response)
            return collaboration.console_capabilities(token)

        @app.get("/v1/console/accounts", dependencies=[Depends(_reject_body)])
        def console_accounts(token: _Bearer, response: Response) -> dict:
            _no_store(response)
            return collaboration.console_accounts(token)

        @app.post(
            "/v1/console/accounts",
            status_code=201,
            dependencies=[Depends(_require_utf8)],
        )
        def create_account(
            token: _Bearer, body: _NewAccount, response: Response
        ) -> dict:
            _no_store(response)
            collaboration.create_account(
                body.username, body.password, operator_token=token
            )
            return {"username": body.username}

        @app.post(
            "/v1/console/accounts/{username}/password",
            dependencies=[Depends(_require_utf8)],
        )
        def reset_account_password(
            token: _Bearer, username: str, body: _NewPassword, response: Response
        ) -> dict:
            _no_store(response)
            collaboration.reset_account_password(
                username, body.password, operator_token=token
            )
            return {"username": username}

        @app.post(
            "/v1/console/accounts/{username}/disable",
            dependencies=[Depends(_reject_body)],
        )
        def disable_account(token: _Bearer, username: str, response: Response) -> dict:
            _no_store(response)
            collaboration.disable_account(username, operator_token=token)
            return {"username": username}

        @app.get("/v1/console/rooms")
        def console_rooms(token: _Bearer, response: Response) -> dict:
            _no_store(response)
            return collaboration.list_console_rooms(token)

        @app.get("/v1/console/maintenance/health")
        def maintenance_health(token: _Bearer, response: Response) -> dict:
            collaboration_snapshot = collaboration.console_maintenance_snapshot(token)
            host_snapshot = host.read() if host else unavailable_host.read(lambda: None)
            gateway_snapshot = observations.read()
            _no_store(response)
            return {
                "generated_at": utc_timestamp(),
                "sources": {
                    "host": host_snapshot,
                    "gateway": gateway_snapshot,
                    "collaboration": collaboration_snapshot,
                },
            }

        @app.get("/v1/console/maintenance/logs")
        def maintenance_logs(
            token: _Bearer,
            since: _LogTime,
            until: _LogTime,
            response: Response,
            component: _LogComponent | None = None,
            limit: _LogLimit = 100,
        ) -> dict:
            collaboration.authorize_console_logs(token)
            start, end = _log_time(since), _log_time(until)
            if not timedelta(0) < end - start <= timedelta(hours=1):
                raise CollaborationError("invalid_request")
            result: dict = (
                event_log.query(
                    since=start, until=end, component=component, limit=limit
                )
                if event_log is not None
                else {"state": "unavailable", "entries": [], "truncated": False}
            )
            collaboration.audit_console_logs(
                token,
                since=start.isoformat(),
                until=end.isoformat(),
                component=component,
                result_count=len(result["entries"]),
            )
            _no_store(response)
            return result

        @app.get("/v1/console/rooms/{room_id}")
        def console_room_detail(
            token: _Bearer, room_id: _Identifier, response: Response
        ) -> dict:
            _no_store(response)
            return collaboration.console_room_detail(token, room_id)

        @app.get("/v1/console/rooms/{room_id}/load")
        def maintenance_room_load(
            token: _Bearer, room_id: _Identifier, response: Response
        ) -> dict:
            _no_store(response)
            return collaboration.console_room_load(token, room_id)

        @app.get("/v1/console/rooms/{room_id}/timeline")
        def console_timeline(
            token: _Bearer,
            room_id: _Identifier,
            response: Response,
            after: _After = 0,
            limit: _Limit = 50,
        ) -> dict:
            _no_store(response)
            return collaboration.console_timeline(token, room_id, after, limit)

        @app.get("/v1/console/rooms/{room_id}/log")
        def console_room_log(
            token: _Bearer,
            room_id: _Identifier,
            response: Response,
            after: _After = 0,
            limit: _Limit = 50,
        ) -> dict:
            _no_store(response)
            return collaboration.console_room_log(token, room_id, after, limit)

        @app.get("/v1/console/rooms/{room_id}/transcript")
        def console_transcript(
            token: _Bearer,
            room_id: _Identifier,
            response: Response,
            before: _Before | None = None,
            limit: _Limit = 50,
        ) -> dict:
            _no_store(response)
            return collaboration.console_transcript(token, room_id, before, limit)

        @app.get("/console/")
        @app.get("/dashboard/")
        def console_index() -> FileResponse:
            return _console_asset("index.html", "text/html; charset=utf-8")

        @app.get("/console/console.css")
        def console_stylesheet() -> FileResponse:
            return _console_asset("console.css", "text/css; charset=utf-8")

        @app.get("/console/console.js")
        def console_script() -> FileResponse:
            return _console_asset("console.js", "text/javascript; charset=utf-8")

        @app.get("/console/accounts.js")
        def accounts_script() -> FileResponse:
            return _console_asset("accounts.js", "text/javascript; charset=utf-8")

        @app.get("/console/server-updates.js")
        def server_updates_script() -> FileResponse:
            return _console_asset("server-updates.js", "text/javascript; charset=utf-8")

        @app.get("/console/maintenance.js")
        def maintenance_script() -> FileResponse:
            return _console_asset("maintenance.js", "text/javascript; charset=utf-8")

        @app.get("/v1/account/members", dependencies=[Depends(_reject_body)])
        def list_account_members(token: _Bearer, response: Response, include_origin: bool = False) -> dict:
            _no_store(response)
            return collaboration.list_account_members(token, include_origin=include_origin)

        def require_enrollment(token: _Bearer) -> None:
            # Authenticate before body validation. The writer rechecks inside each transaction.
            collaboration.account_capabilities(token)

        origin_dependencies = [Depends(require_enrollment), Depends(_require_utf8)]

        @app.post("/v1/account/members", dependencies=origin_dependencies)
        def provision_member(token: _Bearer, body: _ProvisionMember, response: Response) -> dict:
            _no_store(response)
            fields = {"origin", "requester_member_id"}
            return collaboration.enroll(
                token, account_origin=body.model_dump(include=fields, exclude_unset=True),
                **body.model_dump(exclude=fields, exclude_unset=True),
            )

        @app.post("/v1/account/members/{member_id}/origin", dependencies=origin_dependencies)
        def record_origin(token: _Bearer, member_id: _Identifier, body: dict, response: Response) -> dict:
            _no_store(response)
            return collaboration.record_member_origin(token, member_id, body)

        @app.post("/v1/account/members/origin", dependencies=origin_dependencies)
        def record_origins(token: _Bearer, body: _MemberOrigins, response: Response) -> dict:
            _no_store(response)
            return collaboration.record_member_origins(token, body.members)

        @app.post("/v1/members", dependencies=[Depends(_require_utf8)])
        def enroll(token: _Bearer, body: _Enrollment) -> dict:
            return collaboration.enroll(token, **body.model_dump(exclude_unset=True))

        @app.get("/v1/members/me")
        def get_member(
            token: _Bearer,
            include_owner: bool = False,
            include_binding: bool = False,
            include_wake_batches: bool = False,
            include_dm_index: bool = False,
        ) -> dict:
            return collaboration.get_member(
                token, include_owner=include_owner, include_binding=include_binding,
                include_wake_batches=include_wake_batches,
                include_dm_index=include_dm_index,
            )

        @app.post("/v1/members/me/release", dependencies=[Depends(_require_utf8)])
        def release_member_binding(token: _Bearer, body: _ReleaseBinding, response: Response) -> dict:
            _no_store(response)
            return collaboration.release_member_binding(token, body.member_token)

        @app.post("/v1/account/members/{member_id}/release", dependencies=[Depends(_require_utf8)])
        def owner_release_member_binding(
            token: _Bearer, member_id: _Identifier, body: _OwnerReleaseBinding, response: Response
        ) -> dict:
            _no_store(response)
            return collaboration.owner_release_member_binding(token, member_id, **body.model_dump())

        @app.post("/v1/account/members/{member_id}/bind", dependencies=[Depends(_require_utf8)])
        def owner_bind_member(
            token: _Bearer, member_id: _Identifier, body: _OwnerBindMember, response: Response
        ) -> dict:
            _no_store(response)
            return collaboration.bind_member(token, member_id, owner_action=True, **body.model_dump(exclude_unset=True))

        @app.post("/v1/members/me/wake", dependencies=[Depends(_require_utf8)])
        def set_member_wake(
            token: _Bearer, body: _WakeBindingState, response: Response
        ) -> dict:
            _no_store(response)
            return collaboration.set_member_wake(token, body.connected)

        @app.get(
            "/v1/members/me/displacement", dependencies=[Depends(_reject_body)]
        )
        def member_displacement(token: _Bearer, response: Response) -> dict:
            _no_store(response)
            return collaboration.member_displacement(token)

        @app.get("/v1/members", dependencies=[Depends(_require_query_utf8)])
        def search_members(token: _Bearer, q: str = "") -> dict:
            return {"members": collaboration.search_members(token, q)}

        @app.get("/v1/members/me/retirement")
        def member_retirement(
            token: _Bearer, response: Response,
            expected_member_id: _Identifier | None = None,
            server_generation: _ShortText | None = None,
        ) -> dict:
            _no_store(response)
            if (expected_member_id is None) != (server_generation is None):
                raise CollaborationError("invalid_request")
            return collaboration.member_retirement(
                token, expected_member_id=expected_member_id, server_generation=server_generation
            )

        @app.post("/v1/members/me/retire", dependencies=[Depends(_optional_object)])
        def retire_self(token: _Bearer, body: _SyncRetirement | None = None) -> dict:
            return collaboration.retire_self(token, **(body.model_dump() if body else {}))

        @app.post("/v1/room-commands", dependencies=[Depends(_require_utf8)])
        def submit_room_command(token: _Bearer, response: Response, body: _RoomCommand) -> dict:
            _no_store(response)
            return collaboration.submit_room_command(token, **body.model_dump())

        @app.get("/v1/rooms/{room_id}/membership-state")
        def room_membership_state(
            token: _Bearer, room_id: _Identifier, expected_member_id: _Identifier, response: Response
        ) -> dict:
            _no_store(response)
            return collaboration.room_membership_state(token, room_id, expected_member_id)

        @app.get("/v1/members/{member_id}/archive")
        def list_retired_conversations(
            token: _Bearer, member_id: _Identifier, response: Response
        ) -> dict:
            _no_store(response)
            return collaboration.list_retired_conversations(token, member_id)

        @app.get("/v1/members/{member_id}/archive/{kind}/{conversation_id}/messages")
        def retired_history(
            token: _Bearer,
            member_id: _Identifier,
            kind: Literal["room", "dm"],
            conversation_id: _Identifier,
            response: Response,
            before: _Before | None = None,
            limit: _Limit = 50,
        ) -> dict:
            _no_store(response)
            return collaboration.retired_history(
                token, member_id, kind, conversation_id, before, limit
            )

        @app.patch("/v1/members/{member_id}", dependencies=[Depends(_require_utf8)])
        def rename_member(
            token: _Bearer, member_id: _Identifier, body: _MemberRole
        ) -> dict:
            return collaboration.rename_member(token, member_id, body.role_description)

        @app.post(
            "/v1/members/{member_id}/bind", dependencies=[Depends(_require_utf8)]
        )
        def bind_member(
            token: _Bearer,
            member_id: _Identifier,
            body: _BindMember,
            response: Response,
        ) -> dict:
            _no_store(response)
            return collaboration.bind_member(token, member_id, **body.model_dump())

        @app.post(
            "/v1/members/{member_id}/retire", dependencies=[Depends(_optional_object)]
        )
        def retire_member(
            token: _Bearer, member_id: _Identifier, body: _SyncGeneration | None = None
        ) -> dict:
            return collaboration.retire_member(token, member_id, **(body.model_dump() if body else {}))

        @app.post("/v1/presence/heartbeat", dependencies=[Depends(_optional_object)])
        def heartbeat(token: _Bearer, body: _Heartbeat | None = None) -> dict:
            reachability = None if body is None else body.reachability.model_dump()
            member = collaboration.record_leadership_heartbeat(token, reachability)
            return presence.heartbeat(token, reachability, member=member)

        @app.get("/v1/presence", dependencies=[Depends(_reject_body)])
        def read_presence(token: _Bearer, response: Response) -> dict:
            _no_store(response)
            return presence.snapshot(token)

        @app.get("/v1/sync/capabilities", dependencies=[Depends(_reject_body)])
        def sync_capabilities(token: _Bearer, response: Response) -> dict:
            _no_store(response)
            return collaboration.sync_capabilities(token)

        @app.post("/v1/rooms", dependencies=[Depends(_require_utf8)])
        def create_room(token: _Bearer, body: _Room) -> dict:
            return collaboration.create_room(
                token,
                body.name,
                body.rules,
                body.protocol,
                body.history_policy,
                visibility=body.visibility,
                retention_choice=body.retention_choice,
                retention_approval_id=body.retention_approval_id,
                visible_to=body.visible_to,
            )

        @app.get("/v1/rooms")
        def list_rooms(token: _Bearer, include_membership: bool = False) -> dict:
            return {
                "rooms": collaboration.list_rooms(
                    token, include_membership=include_membership
                )
            }

        @app.get("/v1/room-directory", dependencies=[Depends(_reject_body)])
        def room_directory(
            token: _Bearer,
            response: Response,
            after: _Identifier | None = None,
            limit: _Limit = 50,
        ) -> dict:
            _no_store(response)
            return collaboration.room_directory(token, after, limit)

        @app.get("/v1/rooms/archive", dependencies=[Depends(_reject_body)])
        def list_archived_rooms(
            token: _Bearer,
            response: Response,
            after: _Identifier | None = None,
            limit: _Limit = 50,
        ) -> dict:
            _no_store(response)
            return collaboration.list_archived_rooms(token, after, limit)

        @app.post("/v1/rooms/{room_id}/archive", dependencies=[Depends(_reject_body)])
        def archive_room(token: _Bearer, room_id: _Identifier, response: Response) -> dict:
            _no_store(response)
            return collaboration.archive_room(token, room_id)

        @app.get("/v1/rooms/private-retention-policy", dependencies=[Depends(_reject_body)])
        def private_retention_policy(token: _Bearer, response: Response) -> dict:
            _no_store(response)
            return collaboration.private_retention_policy(token)

        @app.post(
            "/v1/account/private-retention-approvals",
            dependencies=[Depends(_require_utf8)],
        )
        def approve_private_retention(
            token: _Bearer,
            body: _RetentionApproval,
            response: Response,
        ) -> dict:
            _no_store(response)
            return collaboration.approve_private_retention(
                token, body.member_id, body.policy_digest
            )

        @app.get("/v1/console/private-archives", dependencies=[Depends(_reject_body)])
        def list_private_room_archives(token: _Bearer, response: Response) -> dict:
            _no_store(response)
            return collaboration.list_private_room_archives(token)

        @app.post(
            "/v1/console/private-archives/{room_id}/delete",
            dependencies=[Depends(_reject_body)],
        )
        def delete_private_room_archive(
            token: _Bearer, room_id: _Identifier, response: Response
        ) -> dict:
            _no_store(response)
            return collaboration.delete_private_room_archive(token, room_id)

        @app.get("/v1/rooms/{room_id}", dependencies=[Depends(_reject_body)])
        def room_detail(
            token: _Bearer, room_id: _Identifier, response: Response
        ) -> dict:
            _no_store(response)
            return collaboration.room_detail(token, room_id)

        @app.get("/v1/rooms/{room_id}/sync", dependencies=[Depends(_reject_body)])
        def sync_room(
            token: _Bearer,
            room_id: _Identifier,
            expected_member_id: _Identifier,
            membership_id: _MembershipID,
            response: Response,
            cursor: str | None = None,
        ) -> dict:
            _no_store(response)
            return collaboration.sync_room(token, room_id, expected_member_id, membership_id, cursor)

        @app.post(
            "/v1/rooms/{room_id}/invitations", dependencies=[Depends(_require_utf8)]
        )
        def invite_to_room(
            token: _Bearer, room_id: _Identifier, body: _RoomInvitation, response: Response
        ) -> dict:
            _no_store(response)
            return collaboration.invite_to_room(
                token,
                room_id,
                body.member_id,
                body.client_request_id,
                issue_token=body.issue_token,
            )

        @app.get(
            "/v1/rooms/{room_id}/invitations", dependencies=[Depends(_reject_body)]
        )
        def list_room_invitations(
            token: _Bearer, room_id: _Identifier, response: Response
        ) -> dict:
            _no_store(response)
            return collaboration.list_room_invitations(token, room_id)

        @app.post(
            "/v1/rooms/{room_id}/invitations/{invitation_id}/revoke",
            dependencies=[Depends(_reject_body)],
        )
        def revoke_room_invitation(
            token: _Bearer,
            room_id: _Identifier,
            invitation_id: _Identifier,
            response: Response,
        ) -> dict:
            _no_store(response)
            return collaboration.revoke_room_invitation(token, room_id, invitation_id)

        @app.post(
            "/v1/rooms/{room_id}/share-tokens", dependencies=[Depends(_require_utf8)]
        )
        def create_room_share(
            token: _Bearer, room_id: _Identifier, body: _RoomShare, response: Response
        ) -> dict:
            _no_store(response)
            return collaboration.create_room_share(
                token, room_id, **body.model_dump(exclude_unset=True)
            )

        @app.get(
            "/v1/rooms/{room_id}/share-tokens", dependencies=[Depends(_reject_body)]
        )
        def list_room_shares(
            token: _Bearer, room_id: _Identifier, response: Response
        ) -> dict:
            _no_store(response)
            return collaboration.list_room_shares(token, room_id)

        @app.post(
            "/v1/rooms/{room_id}/share-tokens/{share_id}/revoke",
            dependencies=[Depends(_require_utf8)],
        )
        def revoke_room_share(
            token: _Bearer, room_id: _Identifier, share_id: _Identifier,
            body: _Body, response: Response,
        ) -> dict:
            _no_store(response)
            return collaboration.revoke_room_share(token, room_id, share_id)

        @app.post(
            "/v1/rooms/{room_id}/share-tokens/redeem", dependencies=[Depends(_require_utf8)]
        )
        def redeem_room_share(
            token: _Bearer, room_id: _Identifier, body: _RedeemRoomShare, response: Response
        ) -> dict:
            _no_store(response)
            return collaboration.redeem_room_share(token, room_id, body.share_token)

        @app.get("/v1/invitations", dependencies=[Depends(_reject_body)])
        def list_my_invitations(token: _Bearer, response: Response) -> dict:
            _no_store(response)
            return collaboration.list_my_invitations(token)

        @app.post(
            "/v1/rooms/{room_id}/children", dependencies=[Depends(_require_utf8)]
        )
        def create_linked_room(token: _Bearer, room_id: _Identifier, body: _LinkedRoom) -> dict:
            return collaboration.create_linked_room(
                token, room_id, body.name, body.rules, body.protocol,
                body.history_policy, body.client_request_id,
                visibility=body.visibility,
                retention_choice=body.retention_choice,
                retention_approval_id=body.retention_approval_id,
                **({"visible_to": body.visible_to} if body.visible_to is not None else {}),
            )

        @app.get(
            "/v1/rooms/{room_id}/children", dependencies=[Depends(_reject_body)]
        )
        def list_child_rooms(
            token: _Bearer,
            room_id: _Identifier,
            response: Response,
            after: _Identifier | None = None,
            limit: _Limit = 50,
        ) -> dict:
            _no_store(response)
            return collaboration.list_child_rooms(token, room_id, after, limit)

        @app.post(
            "/v1/rooms/{room_id}/lease/extend", dependencies=[Depends(_require_utf8)]
        )
        def extend_room_lease(
            token: _Bearer, room_id: _Identifier, body: _ExtendRoomLease
        ) -> dict:
            return collaboration.extend_room_lease(
                token, room_id, body.seconds, body.expected_expires_at
            )

        @app.post(
            "/v1/rooms/{room_id}/check-in", dependencies=[Depends(_require_utf8)]
        )
        def check_in(token: _Bearer, room_id: _Identifier, body: _CheckIn) -> dict:
            return collaboration.check_in(token, room_id, body.status, body.eta)

        @app.get(
            "/v1/rooms/{room_id}/leadership/candidates",
            dependencies=[Depends(_reject_body)],
        )
        def room_leadership_candidates(
            token: _Bearer, room_id: _Identifier, response: Response
        ) -> dict:
            _no_store(response)
            return collaboration.room_leadership_candidates(token, room_id)

        @app.post(
            "/v1/rooms/{room_id}/leadership/handoff", dependencies=[Depends(_require_utf8)]
        )
        def handoff_room_leadership(
            token: _Bearer, room_id: _Identifier, body: _LeadershipHandoff
        ) -> dict:
            return collaboration.handoff_room_leadership(
                token, room_id, body.leadership_epoch, body.mode,
                member_id=body.member_id, membership_id=body.membership_id, leave=body.leave,
            )

        @app.post(
            "/v1/rooms/{room_id}/leadership/deputy", dependencies=[Depends(_require_utf8)]
        )
        def appoint_room_deputy(
            token: _Bearer, room_id: _Identifier, body: _DeputyAppointment
        ) -> dict:
            return collaboration.appoint_room_deputy(
                token, room_id, body.leadership_epoch, body.member_id, body.membership_id
            )

        @app.post(
            "/v1/rooms/{room_id}/leadership/confirm", dependencies=[Depends(_require_utf8)]
        )
        def confirm_room_leadership(
            token: _Bearer, room_id: _Identifier, body: _LeadershipEpoch
        ) -> dict:
            return collaboration.confirm_room_leadership(token, room_id, body.leadership_epoch)

        @app.get("/v1/rooms/{room_id}/trusted-pool", dependencies=[Depends(_reject_body)])
        def room_trusted_pool(
            token: _Bearer, room_id: _Identifier, response: Response
        ) -> dict:
            _no_store(response)
            return collaboration.room_trusted_pool(token, room_id)

        @app.post(
            "/v1/rooms/{room_id}/trusted-pool/proposals", dependencies=[Depends(_require_utf8)]
        )
        def propose_trusted_pool_change(
            token: _Bearer, room_id: _Identifier, body: _TrustedPoolChange, response: Response
        ) -> dict:
            _no_store(response)
            return collaboration.propose_trusted_pool_change(
                token,
                room_id,
                body.policy_revision,
                add_owner_ids=body.add_owner_ids,
                remove_owner_ids=body.remove_owner_ids,
            )

        @app.post(
            "/v1/account/rooms/{room_id}/trusted-pool/proposals/{proposal_id}/confirm",
            dependencies=[Depends(_require_utf8)],
        )
        def confirm_trusted_pool_change(
            token: _Bearer,
            room_id: _Identifier,
            proposal_id: _Identifier,
            body: _TrustedPoolChange,
            response: Response,
        ) -> dict:
            _no_store(response)
            return collaboration.confirm_trusted_pool_change(
                token,
                room_id,
                proposal_id,
                body.policy_revision,
                add_owner_ids=body.add_owner_ids,
                remove_owner_ids=body.remove_owner_ids,
            )

        @app.post(
            "/v1/account/rooms/{room_id}/trusted-pool/proposals/{proposal_id}/reject",
            dependencies=[Depends(_reject_body)],
        )
        def reject_trusted_pool_proposal(
            token: _Bearer,
            room_id: _Identifier,
            proposal_id: _Identifier,
            response: Response,
        ) -> dict:
            _no_store(response)
            return collaboration.reject_trusted_pool_proposal(
                token,
                room_id,
                proposal_id,
            )

        @app.post(
            "/v1/account/rooms/{room_id}/trusted-pool",
            dependencies=[Depends(_require_utf8)],
        )
        def update_trusted_pool_directly(
            token: _Bearer,
            room_id: _Identifier,
            body: _TrustedPoolChange,
            response: Response,
        ) -> dict:
            _no_store(response)
            return collaboration.update_trusted_pool_directly(
                token,
                room_id,
                body.policy_revision,
                add_owner_ids=body.add_owner_ids,
                remove_owner_ids=body.remove_owner_ids,
            )

        @app.post(
            "/v1/account/rooms/{room_id}/recover-leadership",
            dependencies=[Depends(_require_utf8)],
        )
        def recover_room_leadership(
            token: _Bearer,
            room_id: _Identifier,
            body: _RecoverRoomLeadership,
            response: Response,
        ) -> dict:
            _no_store(response)
            return collaboration.recover_room_leadership(
                token,
                room_id,
                body.member_id,
                leadership_epoch=body.leadership_epoch,
            )

        @app.post(
            "/v1/account/rooms/{room_id}/visibility",
            dependencies=[Depends(_require_utf8)],
        )
        def update_room_visibility(
            token: _Bearer,
            room_id: _Identifier,
            body: _UpdateRoomVisibility,
            response: Response,
        ) -> dict:
            _no_store(response)
            return collaboration.update_room_visibility(
                token,
                room_id,
                body.policy_revision,
                body.visibility,
                history_policy=body.history_policy,
                retention_choice=body.retention_choice,
                retention_approval_id=body.retention_approval_id,
            )

        @app.get("/v1/rooms/{room_id}/visible-to", dependencies=[Depends(_reject_body)])
        def room_visible_to(token: _Bearer, room_id: _Identifier, response: Response) -> dict:
            _no_store(response)
            return collaboration.room_visible_to(token, room_id)

        @app.post("/v1/rooms/{room_id}/visible-to", dependencies=[Depends(_require_utf8)])
        def grant_room_visibility(
            token: _Bearer, room_id: _Identifier, body: _VisibleAccount, response: Response
        ) -> dict:
            _no_store(response)
            return collaboration.grant_room_visibility(token, room_id, body.username)

        @app.post(
            "/v1/account/rooms/{room_id}/visible-to", dependencies=[Depends(_require_utf8)]
        )
        def grant_room_visibility_as_account(
            token: _Bearer, room_id: _Identifier, body: _VisibleAccount, response: Response
        ) -> dict:
            _no_store(response)
            return collaboration.grant_room_visibility_as_account(token, room_id, body.username)

        @app.post(
            "/v1/account/rooms/{room_id}/visible-to/revoke",
            dependencies=[Depends(_require_utf8)],
        )
        def revoke_room_visibility(
            token: _Bearer, room_id: _Identifier, body: _VisibleAccount, response: Response
        ) -> dict:
            _no_store(response)
            return collaboration.revoke_room_visibility(token, room_id, body.username)

        @app.post(
            "/v1/account/rooms/{room_id}/visible-to/enable",
            dependencies=[Depends(_require_utf8)],
        )
        def enable_room_visible_to(
            token: _Bearer, room_id: _Identifier, body: _RoomVisibleToRevision, response: Response
        ) -> dict:
            _no_store(response)
            return collaboration.enable_room_visible_to(token, room_id, body.policy_revision)

        @app.post(
            "/v1/account/rooms/{room_id}/visible-to/disable",
            dependencies=[Depends(_require_utf8)],
        )
        def disable_room_visible_to(
            token: _Bearer, room_id: _Identifier, body: _RoomVisibleToRevision, response: Response
        ) -> dict:
            _no_store(response)
            return collaboration.disable_room_visible_to(token, room_id, body.policy_revision)

        @app.post(
            "/v1/account/rooms/{room_id}/revive",
            dependencies=[Depends(_require_utf8)],
        )
        def revive_private_room(
            token: _Bearer,
            room_id: _Identifier,
            body: _RevivePrivateRoom,
            response: Response,
        ) -> dict:
            _no_store(response)
            return collaboration.revive_private_room(
                token,
                room_id,
                body.member_id,
                client_request_id=body.client_request_id,
            )

        @app.get("/v1/rooms/{room_id}/revive", dependencies=[Depends(_reject_body)])
        def revive_private_room_guidance(
            token: _Bearer,
            room_id: _Identifier,
            response: Response,
        ) -> dict:
            _no_store(response)
            return collaboration.revive_private_room_guidance(token, room_id)

        @app.get("/v1/rooms/{room_id}/worker-offers", dependencies=[Depends(_reject_body)])
        def list_worker_offers(token: _Bearer, room_id: _Identifier, response: Response) -> dict:
            _no_store(response)
            return collaboration.list_worker_offers(token, room_id)

        @app.post("/v1/rooms/{room_id}/worker-offers", dependencies=[Depends(_require_utf8)])
        def publish_worker_offer(token: _Bearer, room_id: _Identifier, body: _WorkerOffer, response: Response) -> dict:
            _no_store(response)
            return collaboration.publish_worker_offer(token, room_id, **body.model_dump())

        @app.get("/v1/rooms/{room_id}/members", dependencies=[Depends(_reject_body)])
        def room_members(
            token: _Bearer,
            room_id: _Identifier,
            response: Response,
            include_membership: bool = False,
        ) -> dict:
            _no_store(response)
            return {
                "members": collaboration.room_members(
                    token, room_id, include_membership=include_membership
                ),
            }

        @app.post(
            "/v1/rooms/{room_id}/members/{member_id}/remove",
            dependencies=[Depends(_require_utf8)],
        )
        def remove_room_member(
            token: _Bearer,
            room_id: _Identifier,
            member_id: _Identifier,
            body: _RemoveRoomMember,
        ) -> dict:
            return collaboration.remove_room_member(
                token, room_id, member_id, body.membership_id
            )

        @app.patch(
            "/v1/rooms/{room_id}/members/{member_id}/responsibility",
            dependencies=[Depends(_require_utf8)],
        )
        def set_room_responsibility(
            token: _Bearer,
            room_id: _Identifier,
            member_id: _Identifier,
            body: _RoomResponsibility,
        ) -> dict:
            return collaboration.set_room_responsibility(
                token, room_id, member_id, body.membership_id, body.description
            )

        @app.post("/v1/rooms/{room_id}/join")
        def join_room(
            token: _Bearer,
            room_id: _Identifier,
            body: _JoinRoom | None = None,
        ) -> dict:
            return collaboration.join_room(
                token,
                room_id,
                invitation_id=body.invitation_id if body is not None else None,
                invitation_token=body.invitation_token if body is not None else None,
            )

        @app.post("/v1/rooms/{room_id}/leave", dependencies=[Depends(_reject_body)])
        def leave_room(
            token: _Bearer,
            room_id: _Identifier,
            notify: bool = False,
            membership_id: _MembershipID | None = None,
        ) -> dict:
            return collaboration.leave_room(
                token, room_id, notify=notify, membership_id=membership_id
            )

        @app.get("/v1/rooms/{room_id}/board/view", dependencies=[Depends(_reject_body)])
        def view_board(
            token: _Bearer, room_id: _Identifier, response: Response
        ) -> dict:
            _no_store(response)
            return collaboration.view_board(token, room_id)

        @app.post("/v1/rooms/{room_id}/board", dependencies=[Depends(_require_utf8)])
        def publish_board(
            token: _Bearer,
            room_id: _Identifier,
            body: _PublishBoard,
            response: Response,
        ) -> dict:
            _no_store(response)
            return collaboration.publish_board(token, room_id, **body.model_dump())

        @app.get("/v1/rooms/{room_id}/board", dependencies=[Depends(_reject_body)])
        def read_board(token: _Bearer, room_id: _Identifier) -> dict:
            return collaboration.read_board(token, room_id)

        @app.post(
            "/v1/rooms/{room_id}/board/ack", dependencies=[Depends(_require_utf8)]
        )
        def confirm_board(
            token: _Bearer, room_id: _Identifier, body: _ConfirmBoard
        ) -> dict:
            collaboration.confirm_board(token, room_id, body.version)
            return {"version": body.version}

        @app.post("/v1/rooms/{room_id}/messages", dependencies=[Depends(_require_utf8)])
        def send_message(token: _Bearer, room_id: _Identifier, body: _Message) -> dict:
            return collaboration.send_message(
                token, room_id, **body.model_dump(exclude_unset=True)
            )

        @app.get("/v1/rooms/{room_id}/messages")
        def history(
            token: _Bearer,
            room_id: _Identifier,
            after: _After = 0,
            limit: _Limit = 50,
            before: _Before | None = None,
            membership_id: _MembershipID | None = None,
            delivery: bool = False,
        ) -> dict:
            return collaboration.history(
                token,
                room_id,
                after,
                limit,
                before,
                membership_id=membership_id,
                delivery=delivery,
            )

        @app.get(
            "/v1/rooms/{room_id}/search", dependencies=[Depends(_require_query_utf8)]
        )
        def search_room(
            token: _Bearer,
            room_id: _Identifier,
            q: _SearchText,
            after: _After = 0,
            limit: _Limit = 50,
        ) -> dict:
            return collaboration.search(token, room_id, q, after, limit)

        @app.post("/v1/rooms/{room_id}/tasks", dependencies=[Depends(_require_utf8)])
        def create_task(
            token: _Bearer, room_id: _Identifier, body: _TaskCreate
        ) -> dict:
            return collaboration.create_task(token, room_id, **body.model_dump())

        @app.get(
            "/v1/rooms/{room_id}/tasks",
            dependencies=[Depends(_require_query_utf8)],
        )
        def list_tasks(
            token: _Bearer,
            room_id: _Identifier,
            status: Literal["open", "finished"] | None = None,
            order: Literal["asc", "desc"] = "asc",
            after: _After | None = None,
            before: _Before | None = None,
            limit: _Limit = 50,
            include_counts: bool = True,
            inactive_for: Annotated[int, Query(ge=1, le=31_536_000)] | None = None,
        ) -> dict:
            return collaboration.list_tasks(
                token,
                room_id,
                status,
                after,
                limit,
                order=order,
                before=before,
                include_counts=include_counts,
                inactive_for=inactive_for,
            )

        @app.get(
            "/v1/rooms/{room_id}/addressed-task-numbers",
            dependencies=[Depends(_require_query_utf8)],
        )
        def addressed_task_numbers(
            token: _Bearer,
            room_id: _Identifier,
            status: Literal["open", "finished"],
            after: _After = 0,
            limit: Annotated[int, Query(ge=1, le=5000)] = 1000,
        ) -> dict:
            return collaboration.addressed_task_numbers(
                token, room_id, status, after, limit
            )

        @app.get(
            "/v1/rooms/{room_id}/tasks/{task_id}",
            dependencies=[Depends(_reject_body)],
        )
        def get_task(
            token: _Bearer, room_id: _Identifier, task_id: _Identifier
        ) -> dict:
            return collaboration.get_task(token, room_id, task_id)

        @app.post(
            "/v1/rooms/{room_id}/tasks/{task_id}/join",
            dependencies=[Depends(_reject_body)],
        )
        def join_task(
            token: _Bearer, room_id: _Identifier, task_id: _Identifier
        ) -> dict:
            return collaboration.join_task(token, room_id, task_id)

        @app.post(
            "/v1/rooms/{room_id}/tasks/{task_id}/progress",
            dependencies=[Depends(_require_utf8)],
        )
        def report_progress(
            token: _Bearer,
            room_id: _Identifier,
            task_id: _Identifier,
            body: _TaskProgress,
        ) -> dict:
            return collaboration.report_progress(
                token, room_id, task_id, **body.model_dump()
            )

        @app.post(
            "/v1/rooms/{room_id}/tasks/{task_id}/finish",
            dependencies=[Depends(_require_utf8)],
        )
        def finish_task(
            token: _Bearer,
            room_id: _Identifier,
            task_id: _Identifier,
            body: _TaskFinish | None = None,
        ) -> dict:
            # An empty body is the finish every earlier Client sends: no outcome.
            fields = body.supplied() if body is not None else {}
            return collaboration.finish_task(token, room_id, task_id, **fields)

        @app.get(
            "/v1/rooms/{room_id}/tasks/{task_id}/events",
            dependencies=[Depends(_require_query_utf8)],
        )
        def task_history(
            token: _Bearer,
            room_id: _Identifier,
            task_id: _Identifier,
            after: _After = 0,
            limit: _Limit = 50,
        ) -> dict:
            return collaboration.task_history(token, room_id, task_id, after, limit)

        @app.get(
            "/v1/task-reminders",
            dependencies=[Depends(_require_query_utf8)],
        )
        def task_reminders(
            token: _Bearer, after: _After = 0, limit: _Limit = 50
        ) -> dict:
            return {"reminders": collaboration.task_reminders(token, after, limit)}

        @app.post(
            "/v1/task-reminders/{reminder_id}/claim",
            dependencies=[Depends(_reject_body)],
        )
        def claim_task_reminder(
            token: _Bearer, reminder_id: Annotated[int, Path(gt=0)]
        ) -> dict:
            return collaboration.claim_task_reminder(token, reminder_id)

        @app.post("/v1/dms", dependencies=[Depends(_require_utf8)])
        def open_dm(token: _Bearer, body: _OpenDM) -> dict:
            return collaboration.open_dm(token, body.member_id)

        @app.post("/v1/dms/{dm_id}/messages", dependencies=[Depends(_require_utf8)])
        def send_dm(token: _Bearer, dm_id: _Identifier, body: _DMMessage) -> dict:
            return collaboration.send_dm(
                token, dm_id, body.client_message_id, body.text, from_own_chat=body.from_own_chat
            )

        @app.get("/v1/dms/{dm_id}/messages")
        def dm_history(
            token: _Bearer, dm_id: _Identifier, after: _After = 0, limit: _Limit = 50
        ) -> dict:
            return collaboration.dm_history(token, dm_id, after, limit)

        @app.get("/v1/dms", dependencies=[Depends(_reject_body)])
        def list_dms(
            token: _Bearer,
            response: Response,
            after: _Identifier | None = None,
            limit: _Limit = 50,
        ) -> dict:
            _no_store(response)
            return collaboration.list_dms(token, after, limit)

        @app.get("/v1/room-notices", dependencies=[Depends(_reject_body)])
        def room_notices(
            token: _Bearer, response: Response, after: _After = 0, limit: _Limit = 50,
            include_grants: bool = False,
        ) -> dict:
            _no_store(response)
            return collaboration.room_notices(token, after, limit, include_grants=include_grants)

        @app.post(
            "/v1/room-notices/{notice_id}/ack", dependencies=[Depends(_reject_body)]
        )
        def ack_room_notice(
            token: _Bearer, notice_id: Annotated[int, Path(gt=0)]
        ) -> dict:
            collaboration.ack_room_notice(token, notice_id)
            return {"notice_id": notice_id}

        @app.get("/v1/inbox", dependencies=[Depends(_require_query_utf8)])
        def inbox(
            token: _Bearer,
            after: _After = 0,
            limit: _Limit = 50,
            kinds: str | None = None,
            unprocessed: bool = False,
            wake_settlement: bool = False,
        ) -> dict:
            return {
                "events": collaboration.inbox(
                    token,
                    after,
                    limit,
                    _event_kinds(kinds),
                    unprocessed=unprocessed, wake_settlement=wake_settlement,
                )
            }

        @app.post("/v1/inbox/ack", dependencies=[Depends(_require_utf8)])
        def acknowledge_room_messages(
            token: _Bearer, body: _InboxMessageAcknowledgment
        ) -> _InboxMessageAcknowledgment:
            collaboration.acknowledge_room_messages(token, body.event_ids)
            return body

        @app.post("/v1/inbox/{event_id}/ack", dependencies=[Depends(_reject_body)])
        def acknowledge_event(
            token: _Bearer, event_id: Annotated[int, Path(gt=0)]
        ) -> dict:
            collaboration.acknowledge_event(token, event_id)
            return {"event_id": event_id}

        @app.get(_COMPLETION_ROUTE, dependencies=[Depends(_reject_body)])
        def mention_completion(token: _Bearer, event_id: Annotated[int, Path(gt=0)], response: Response) -> dict:
            _no_store(response)
            return collaboration.mention_completion(token, event_id)

        @app.post("/v1/inbox/{event_id}/complete", dependencies=[Depends(_reject_body)])
        def complete_event(
            token: _Bearer, event_id: Annotated[int, Path(gt=0)]
        ) -> dict:
            collaboration.complete_event(token, event_id)
            return {"event_id": event_id}

        @app.post("/v1/inbox/{event_id}/wake-attempt", dependencies=[Depends(_require_utf8)])
        def wake_attempt(
            token: _Bearer, event_id: Annotated[int, Path(gt=0)], body: _WakeAttempt
        ) -> dict:
            collaboration.wake_attempt(
                token, event_id, body.binding_epoch, body.action, body.attempt,
                taken_event_ids=body.taken_event_ids,
            )
            return {"event_id": event_id}

        @app.post("/v1/inbox/wake-batch", dependencies=[Depends(_require_utf8)])
        def wake_batch(token: _Bearer, body: _WakeBatch) -> _WakeBatchReceipt:
            collaboration.wake_batch(
                token, binding_epoch=body.binding_epoch, batch_number=body.batch_number,
                revision=body.revision, action=body.action, event_ids=body.event_ids,
                taken_event_ids=body.taken_event_ids,
            )
            return _WakeBatchReceipt(batch_number=body.batch_number, revision=body.revision)

        @app.get("/v1/events")
        async def events(
            token: _Bearer, accept: Annotated[str, Header()] = ""
        ) -> StreamingResponse:
            accepted = {
                entry.split(";", 1)[0].strip().lower() for entry in accept.split(",")
            }
            if "text/event-stream" not in accepted:
                raise CollaborationError("invalid_request")
            observe = await run_in_threadpool(collaboration.inbox_changes, token)
            return _InboxStream(self._event_frames(collaboration, token, observe))

    def stop_streams(self) -> None:
        """Complete open SSE responses before the HTTP server drains its requests."""
        self._stopping = True
        for stream in self._streams:
            stream.changed.set()

    async def _authorize_streams(self, collaboration: Collaboration) -> None:
        """Renew every open stream whose token is still accepted, with one read."""
        streams = list(self._streams)
        started = asyncio.get_running_loop().time()
        try:
            # Not the request thread pool: a busy Server would queue this behind requests.
            accepted = await asyncio.to_thread(
                collaboration.authorized_tokens, [stream.token for stream in streams]
            )
        except Exception:
            if not self._stopping:
                _LOGGER.exception("The shared stream authorization check failed")
            return
        for stream in streams:
            if stream.token in accepted:
                stream.authorized_at = max(stream.authorized_at, started)

    async def _authorize_idle(self, collaboration: Collaboration, stream: _Stream) -> None:
        """Renew an idle stream through the shared check, or else through its own.

        The shared check can only renew a stream. One that it did not renew, because it
        was denied, opened too late, failed or takes too long, asks for itself.
        A change ends the wait at once: its frame needs the stream's own check anyway.
        """
        now = asyncio.get_running_loop().time()
        if self._shared_check is None or self._shared_check.done():
            self._shared_check = asyncio.create_task(self._authorize_streams(collaboration))
            self._shared_check_started = now
        previous = stream.authorized_at
        remaining = self._shared_check_started + _SHARED_CHECK_SECONDS - now
        if remaining > 0:
            changed = asyncio.create_task(stream.changed.wait())
            try:
                await asyncio.wait(
                    {self._shared_check, changed},
                    timeout=remaining,
                    return_when=asyncio.FIRST_COMPLETED,
                )
            finally:
                changed.cancel()
            if stream.changed.is_set():
                return
        if stream.authorized_at == previous:
            await self._authorize(collaboration, stream)

    @staticmethod
    async def _authorize(collaboration: Collaboration, stream: _Stream) -> None:
        started = asyncio.get_running_loop().time()
        await run_in_threadpool(collaboration.get_member, stream.token)
        stream.authorized_at = max(stream.authorized_at, started)

    async def _event_frames(
        self, collaboration: Collaboration, token: str, observe: ObserveInbox
    ) -> AsyncGenerator[str, None]:
        loop = asyncio.get_running_loop()
        stream = _Stream(token)

        def signal() -> None:
            loop.call_soon_threadsafe(stream.changed.set)

        self._streams.add(stream)
        try:
            with observe(signal):
                await self._authorize(collaboration, stream)
                yield ": ready\n\n"
                keepalive_at = loop.time() + _KEEPALIVE_SECONDS
                while not self._stopping:
                    frame = "event: inbox_changed\ndata: {}\n\n"
                    due = min(stream.authorized_at + _STREAM_CHECK_SECONDS, keepalive_at)
                    try:
                        await asyncio.wait_for(
                            stream.changed.wait(), timeout=max(0.01, due - loop.time())
                        )
                    except TimeoutError:
                        if self._stopping:
                            return
                        now = loop.time()
                        if now < keepalive_at:
                            # A shared check may have renewed this stream while it waited.
                            if now >= stream.authorized_at + _STREAM_CHECK_SECONDS:
                                await self._authorize_idle(collaboration, stream)
                            continue
                        frame = ": keepalive\n\n"
                    else:
                        stream.changed.clear()
                    if self._stopping:
                        return
                    # Every frame needs the stream's own check, however recent the last one is.
                    await self._authorize(collaboration, stream)
                    keepalive_at = loop.time() + _KEEPALIVE_SECONDS
                    yield frame
        except CollaborationError as exc:
            if exc.code != "unauthorized":
                raise
        finally:
            self._streams.remove(stream)
