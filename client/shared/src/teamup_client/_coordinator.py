import asyncio
import hashlib
import json
import re
import secrets
import sqlite3
import time
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from functools import partial
from random import uniform

from ._catch_up import Backlog, Contact, catch_up_notice, select_rooms
from ._config import Binding, owner_key
from ._console_data import ConsoleSession
from ._desktop import PREVIEW_LIMIT, TITLE_LIMIT, clean
from ._harness import HARNESS_KINDS, owned_socket, wake_prompt
from ._notices import binding_scope
from ._protocol import is_integer, is_string, is_uuid
from ._reachability import WakeOutcomes, reachability_report
from ._room_control_notices import (
    LEADER_KINDS,
    OBSOLETE_CODES,
    drain_room_notices,
    leadership_notice_is_current,
    wake_text,
    wakes_harness,
)
from ._task_notices import drain_task_reminders
from ._upstream import console_account_owner, unavailable
from .ipc import ClientError

ROLE = partial(is_string, limit=200)
BOARD_TEXT = partial(is_string, limit=8_000)

MESSAGE_KEY = partial(is_string, limit=128)
SEARCH = partial(is_string, require_content=False)
QUERY = partial(is_string, limit=200)
AFTER = partial(is_integer, minimum=0)
BEFORE = partial(is_integer, minimum=1)
POSITIVE = partial(is_integer, minimum=1)
LIMIT = partial(is_integer, minimum=1, maximum=100)
PAGE = {"after": AFTER, "limit": LIMIT}
HISTORY = {"after": AFTER, "before": BEFORE, "limit": LIMIT}
ROOM = {"room_id": is_uuid}
LEADERSHIP = {**ROOM, "leadership_epoch": POSITIVE}
TASK = {**ROOM, "task_id": is_uuid}
DM = {"dm_id": is_uuid}
HISTORY_POLICIES = ("retained", "since_joining")
HANDOFF_MODES = ("choose", "auto", "defer")
TASK_STATUSES = ("open", "finished")
PRESENCE_INTERVAL = 15
# Spacing between early heartbeats sent because the reachability report changed.
REACHABILITY_RENEWAL_SPACING = 1
TASK_REMINDER_POLL_INTERVAL = 1
MEMBER_REJECTION_RETRY_SECONDS = 5
MEMBER_REJECTION_MAX_RETRY_SECONDS = 60
MEMBER_REJECTIONS = frozenset({"not_registered", "unauthorized", "member_identity_changed"})


def _profile_text(value, limit):
    return is_string(value, limit) and value == value.strip() and value.isprintable()


def _member_name(value):
    return _profile_text(value, 200) and len(value.split()) <= 3

def _membership_id(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{32}", value) is not None


def _history_policy(value):
    return value in HISTORY_POLICIES


def _task_status(value):
    return value in TASK_STATUSES


def _mention(value):
    return value is None or is_uuid(value)


def _optional_text(value):
    return value is None or BOARD_TEXT(value)


def _assignment(value):
    if value is None:
        return True
    return (
        isinstance(value, dict)
        and value.keys() <= {"closing_criteria", "eta"}
        and BOARD_TEXT(value.get("closing_criteria"))
        and (value.get("eta") is None or MESSAGE_KEY(value["eta"]))
    )


def _addresses(value, *, minimum=0, maximum=100):
    return (
        isinstance(value, list)
        and minimum <= len(value) <= maximum
        and all(is_uuid(item) for item in value)
        and len({item.lower() for item in value}) == len(value)
    )


@dataclass(frozen=True)
class Operation:
    verb: str = ""
    route: str = ""
    required: dict = field(default_factory=dict)
    optional: dict = field(default_factory=dict)


OPERATIONS = {
    "register": Operation(
        "POST",
        "/members",
        optional={
            "name": _member_name,
            "description": partial(_profile_text, limit=160),
            "role_description": ROLE,
        },
    ),
    "retire_identity": Operation("POST", "/members/me/retire"),
    "find_members": Operation("GET", "/members", optional={"q": SEARCH}),
    "list_rooms": Operation("GET", "/rooms"),
    "list_archived_rooms": Operation(
        "GET", "/rooms/archive", optional={"after": is_uuid, "limit": LIMIT}
    ),
    "archive_room": Operation("POST", "/rooms/{room_id}/archive", ROOM),
    "create_room": Operation(
        "POST",
        "/rooms",
        {"name": ROLE},
        {
            "rules": BOARD_TEXT,
            "protocol": BOARD_TEXT,
            "history_policy": _history_policy,
        },
    ),
    "create_linked_room": Operation(
        "POST",
        "/rooms/{parent_room_id}/children",
        {"parent_room_id": is_uuid, "name": ROLE, "client_request_id": MESSAGE_KEY},
        {"rules": BOARD_TEXT, "protocol": BOARD_TEXT, "history_policy": _history_policy},
    ),
    "list_child_rooms": Operation(
        "GET", "/rooms/{room_id}/children", ROOM, {"after": is_uuid, "limit": LIMIT}
    ),
    "invite_to_room": Operation(
        "POST",
        "/rooms/{room_id}/invitations",
        {**ROOM, "member_id": is_uuid, "client_request_id": MESSAGE_KEY},
    ),
    "extend_room_lease": Operation(
        "POST",
        "/rooms/{room_id}/lease/extend",
        {
            **ROOM,
            "seconds": partial(is_integer, minimum=1, maximum=3600),
            "expected_expires_at": MESSAGE_KEY,
        },
    ),
    "room_leadership_candidates": Operation(
        "GET", "/rooms/{room_id}/leadership/candidates", ROOM
    ),
    "handoff_room_leadership": Operation(
        "POST",
        "/rooms/{room_id}/leadership/handoff",
        {**LEADERSHIP, "mode": lambda value: value in HANDOFF_MODES},
        {"member_id": is_uuid, "membership_id": _membership_id, "leave": lambda value: type(value) is bool},
    ),
    "appoint_room_deputy": Operation(
        "POST",
        "/rooms/{room_id}/leadership/deputy",
        {**LEADERSHIP, "member_id": is_uuid, "membership_id": _membership_id},
    ),
    "confirm_room_leadership": Operation(
        "POST", "/rooms/{room_id}/leadership/confirm", LEADERSHIP
    ),
    "check_in": Operation(
        "POST",
        "/rooms/{room_id}/check-in",
        {**ROOM, "status": partial(is_string, limit=280)},
        {"eta": lambda value: value is None or partial(is_string, limit=64)(value)},
    ),
    "join_room": Operation("POST", "/rooms/{room_id}/join", ROOM, {"client_request_id": MESSAGE_KEY}),
    "leave_room": Operation("POST", "/rooms/{room_id}/leave", ROOM, {"client_request_id": MESSAGE_KEY}),
    "list_room_members": Operation("GET", "/rooms/{room_id}/members", ROOM),
    "remove_room_member": Operation(
        "POST",
        "/rooms/{room_id}/members/{member_id}/remove",
        {**ROOM, "member_id": is_uuid, "membership_id": _membership_id},
    ),
    "get_board": Operation("GET", "/rooms/{room_id}/board", ROOM),
    "ack_board": Operation(
        "POST", "/rooms/{room_id}/board/ack", {**ROOM, "version": POSITIVE}
    ),
    "send_message": Operation(
        "POST",
        "/rooms/{room_id}/messages",
        {**ROOM, "client_message_id": MESSAGE_KEY, "text": BOARD_TEXT},
        {
            "mention_member_id": _mention,
            "mention_member_ids": partial(_addresses, minimum=1, maximum=16),
        },
    ),
    "read_messages": Operation("GET", "/rooms/{room_id}/messages", ROOM, HISTORY),
    "search_room": Operation(
        "GET", "/rooms/{room_id}/search", {**ROOM, "q": QUERY}, PAGE
    ),
    "create_task": Operation(
        "POST",
        "/rooms/{room_id}/tasks",
        {**ROOM, "client_task_id": MESSAGE_KEY, "title": ROLE},
        {
            "description": _optional_text,
            "addressed_member_ids": _addresses,
            "assignment": _assignment,
        },
    ),
    "list_tasks": Operation(
        "GET",
        "/rooms/{room_id}/tasks",
        ROOM,
        {**PAGE, "status": _task_status},
    ),
    "get_task": Operation("GET", "/rooms/{room_id}/tasks/{task_id}", TASK),
    "join_task": Operation("POST", "/rooms/{room_id}/tasks/{task_id}/join", TASK),
    "report_progress": Operation(
        "POST",
        "/rooms/{room_id}/tasks/{task_id}/progress",
        {**TASK, "client_progress_id": MESSAGE_KEY, "note": BOARD_TEXT},
    ),
    "finish_task": Operation("POST", "/rooms/{room_id}/tasks/{task_id}/finish", TASK),
    "task_history": Operation(
        "GET", "/rooms/{room_id}/tasks/{task_id}/events", TASK, PAGE
    ),
    "open_dm": Operation("POST", "/dms", {"member_id": is_uuid}),
    "send_dm": Operation(
        "POST",
        "/dms/{dm_id}/messages",
        {**DM, "client_message_id": MESSAGE_KEY, "text": BOARD_TEXT},
    ),
    "read_dm": Operation("GET", "/dms/{dm_id}/messages", DM, PAGE),
    "notifications": Operation(optional=PAGE),
    "mention_status": Operation(),
}
LOOKUP_TIMEOUT = 2
ROOM_NAME_RETRY_DELAY = 5
# Resumable session addresses carry no secrets and persist across Client restarts.
PERSISTED_LEASE_KINDS = frozenset({"codex", "kimi", "antigravity", "dsh"})
SESSION_KEY = partial(is_string, limit=128)
TOKEN = partial(is_string, limit=4096)


def _uuids(value):
    return (
        isinstance(value, list)
        and len(value) <= 100
        and all(is_uuid(item) for item in value)
    )


IDENTITY = {"harness_instance_id": SESSION_KEY, "session_key": SESSION_KEY}
OWNER_OPERATIONS = {
    "sessions": Operation(),
    "decide_session": Operation(
        required={
            **IDENTITY,
            "state": lambda value: value in ("approved", "rejected"),
        }
    ),
    "set_wake": Operation(required={**IDENTITY, "rooms": _uuids, "senders": _uuids}),
    "leave_session_room": Operation(required={**IDENTITY, **ROOM}),
    "retire_session": Operation(required=IDENTITY),
}


@dataclass(frozen=True, eq=False)
class Lease:
    """Where a live session can be reached. Held in memory only."""

    kind: str
    address: str
    token: str | None = field(default=None, repr=False)


@dataclass
class Session:
    binding: Binding
    scope: str
    revision: int
    kind: str | None = None
    member_id: str | None = None
    owner_id: str | None = None
    retirement_generation: str | None = None
    inconsistent: bool = False
    retryable_from_revision: int | None = None
    identity_ready: asyncio.Event = field(default_factory=asyncio.Event)
    verification: asyncio.Lock = field(default_factory=asyncio.Lock)
    retirement: asyncio.Lock = field(default_factory=asyncio.Lock)
    inbox_changed: asyncio.Event = field(default_factory=asyncio.Event)
    registered: asyncio.Event = field(default_factory=asyncio.Event)
    presence_ready: asyncio.Event = field(default_factory=asyncio.Event)
    notices_changed: asyncio.Event = field(default_factory=asyncio.Event)
    harness_changed: asyncio.Event = field(default_factory=asyncio.Event)
    reachability_changed: asyncio.Event = field(default_factory=asyncio.Event)
    wake_outcomes: WakeOutcomes = field(default_factory=WakeOutcomes)
    room_name_lookup: asyncio.Lock = field(default_factory=asyncio.Lock)
    room_name_retry_at: dict[str, float] = field(default_factory=dict)
    workers: list = field(default_factory=list)
    contact: Contact = field(default_factory=Contact)

    @property
    def identity(self):
        return self.binding.harness_instance_id, self.binding.session_key


@dataclass(frozen=True)
class ConfirmedBinding:
    session_id: str
    member_id: str
    token: str = field(repr=False)
    scope: str
    revision: int
    server_profile: str
    account_id: str


def _valid(operation, params):
    if params.get("mention_member_id") is not None and "mention_member_ids" in params:
        return False
    return (
        operation.required.keys() <= params.keys()
        and params.keys() <= operation.required.keys() | operation.optional.keys()
        and all(
            validator(params[name])
            for name, validator in (operation.required | operation.optional).items()
            if name in params
        )
    )


def valid_session(value):
    return (
        value is None
        or isinstance(value, dict)
        and set(value) == {"id", "kind"}
        and SESSION_KEY(value["id"])
        and value["kind"] in HARNESS_KINDS
    )


class Coordinator:
    def __init__(
        self, config, upstream, notices, notice_output, notifier, drivers, *,
        signed_in_console=False,
        open_console=None,
        transport_ready=None,
    ):
        self._server_url = config.server_url
        self._signed_in_console = signed_in_console and config.account_token is not None
        self._account_token = config.account_token
        self._account_verification = asyncio.Lock()
        self._account_verified = False
        self._account_owner = None
        self._registration_token = config.account_token or config.enrollment_key
        self._owner_key = owner_key(config)
        server_socket = getattr(config, "server_socket", None)
        profile = f"{self._server_url}\0{server_socket or ''}"
        self._server_profile = (
            config.remember_scope if getattr(config, "managed_ssh", None) is not None
            else hashlib.sha256(profile.encode()).hexdigest()
        )
        self._state_profile = self._server_url if server_socket is None else self._server_profile
        self._room_commands = None
        self._room_invalidator = None
        self._console_room_hints = set()
        self._open_console = open_console
        self._upstream = upstream
        self._transport_ready = transport_ready
        self._notices = notices
        self._notice_output = notice_output
        self._notifier = notifier
        self._drivers = drivers
        self._clock = time.time
        self._static = {
            binding.binding_key: (binding.harness_instance_id, binding.session_key)
            for binding in config.bindings
        }
        self._static_bindings = {binding.binding_key: binding for binding in config.bindings}
        self._codex_static = {
            (binding.codex_install, binding.session_key.lower()): self._static[binding.binding_key]
            for binding in config.bindings
            if binding.codex_install is not None
        }
        self._installs = {install.binding_key: install for install in config.installs}
        self._install_harnesses = {
            install.harness_instance_id for install in config.installs
        }
        self._leases: dict[tuple[str, str], Lease] = {}
        # Cleared for this Server when it rejects the heartbeat body (older Servers).
        self._reachability_supported = True
        self._watching = False
        self._sessions: dict[tuple[str, str], Session] = {}
        self._revision = 0
        self._room_revision = 0
        self._retired = notices.retired_sessions(self._state_profile)
        self._authorized_legacy_archives: set[str] = set()
        self._pending_retirements: dict[tuple[str, str], tuple[Session, dict]] = {}
        for binding in config.bindings:
            if (binding.harness_instance_id, binding.session_key) not in self._retired:
                self._add_session(binding)
        pending_sessions = set()
        for row in notices.sessions():
            identity = (row["harness_instance_id"], row["session_key"])
            if identity[0] not in self._install_harnesses or identity in self._retired:
                continue
            if row["state"] == "approved":
                self._add_session(self._session_binding(row))
            elif row["state"] == "pending":
                pending_sessions.add(identity)
        for identity, (kind, address) in notices.session_leases().items():
            if kind not in PERSISTED_LEASE_KINDS or not (
                identity in self._sessions or identity in pending_sessions
            ):
                # Do not resurrect an address if this identity is configured again later.
                notices.delete_session_lease(*identity)
                continue
            self._identify(identity, kind)
            # Backfill legacy dynamic rows from their persisted endpoint evidence.
            notices.set_session_harness(*identity, kind)
            self._leases[identity] = Lease(kind, address)

    # Identity ---------------------------------------------------------------

    @staticmethod
    def _session_binding(row):
        return Binding(
            binding_key="",
            member_token=row["member_token"],
            harness_instance_id=row["harness_instance_id"],
            session_key=row["session_key"],
            harness=row["harness"],
        )

    def _add_session(self, binding):
        scope = binding_scope(self._state_profile, binding)
        member, owner, retirement = self._notices.binding_member(scope) or (None, None, None)
        self._revision += 1
        session = Session(
            binding, scope, self._revision, kind=binding.harness,
            member_id=member, owner_id=owner,
            retirement_generation=retirement,
            retryable_from_revision=self._revision if member is not None else None,
            contact=Contact(last_contact=self._notices.last_contact(scope)),
        )
        if member is None and not self._signed_in_console:
            session.identity_ready.set()
        self._sessions[session.identity] = session
        if self._watching:
            self._start(session)
        return session

    def _advance_binding(self, session):
        self._revision += 1
        session.revision = self._revision

    def _suspend_binding(self, session, *, inconsistent=False, retryable=True):
        had_read_scope = session.identity_ready.is_set() or session.retryable_from_revision is not None
        if inconsistent or not retryable:
            session.retryable_from_revision = None
        elif (
            session.identity_ready.is_set() and session.member_id is not None
            and session.retryable_from_revision is None
        ):
            session.retryable_from_revision = session.revision
        changed = inconsistent and not session.inconsistent
        if session.identity_ready.is_set() or session.inconsistent != inconsistent:
            self._advance_binding(session)
        session.inconsistent = inconsistent
        session.identity_ready.clear()
        session.presence_ready.clear()
        session.inbox_changed.set()
        if changed:
            self._invalidate_binding(session)
        elif not retryable and had_read_scope:
            self._invalidate_rooms(session)

    def _suspended(self, session):
        return (
            session.retirement_generation is not None
            or session.identity in self._pending_retirements
        )

    def _require_approved(self, session):
        if session.identity in self._retired or session.identity in self._pending_retirements:
            raise self._retired_error()
        if session.retirement_generation is not None:
            raise self._retirement_pending_error()
        if self._sessions.get(session.identity) is not session:
            raise ClientError("not_found", "Unknown or unapproved session")

    @staticmethod
    def _member_changed():
        return ClientError("member_identity_changed", "The approved TeamUp member has changed")

    def _require_binding(self, session, revision=None):
        self._require_approved(session)
        if session.inconsistent:
            raise self._member_changed()
        if not session.identity_ready.is_set() or (
            revision is not None and revision != session.revision
        ):
            raise unavailable()

    async def verify_account(self):
        """Resolve the signed-in Console's owner once for this activation."""
        if not self._signed_in_console:
            return None
        async with self._account_verification:
            if not self._account_verified:
                self._account_owner = await self.verify_console_account()
                self._account_verified = True
        return self._account_owner

    async def verify_console_account(self, *, include_session_status=False):
        if not self._signed_in_console:
            return None
        return await console_account_owner(
            self._upstream.request, self._account_token, include_session_status=include_session_status,
        )

    async def verify_console_bindings(self):
        """Populate the first workspace with bindings checked at sign-in."""
        if not self._signed_in_console:
            return
        await self.verify_account()
        reads = asyncio.Semaphore(8)

        async def verify(identity):
            async with reads:
                await self.confirmed_binding(self._console_id(identity))

        async def verify_archive(record):
            async with reads:
                with suppress(ClientError, OSError):
                    await self._authorize_legacy_archive(record["scope"], record["member_id"])

        archives = [
            record for record in self._retired.values() if record.get("owner_id") is None
        ]
        with suppress(TimeoutError):
            async with asyncio.timeout(3):
                await asyncio.gather(
                    *(verify(identity) for identity in tuple(self._sessions)),
                    *(verify_archive(record) for record in archives),
                )

    async def _verify_session_owner(self, session, owner_id):
        if self._signed_in_console and owner_id is not None and await self.verify_account() != owner_id:
            self._suspend_binding(session, inconsistent=True)
            raise self._member_changed()

    async def _confirm_member(self, session, profile, owner_id=None):
        self._require_approved(session)
        member_id = profile.get("member_id")
        if not is_uuid(member_id):
            if session.member_id is not None:
                self._suspend_binding(session, inconsistent=session.inconsistent)
            raise unavailable()
        member_id = member_id.lower()
        if session.member_id is not None and session.member_id != member_id:
            self._suspend_binding(session, inconsistent=True)
            raise self._member_changed()
        await self._verify_session_owner(session, owner_id or session.owner_id)
        self._require_approved(session)
        if owner_id is not None:
            if not is_string(owner_id, 256):
                raise unavailable()
            if session.owner_id is not None and session.owner_id != owner_id:
                self._suspend_binding(session, inconsistent=True)
                raise self._member_changed()
        # Reconfirming the same member and owner preserves the retryable revision window.
        if session.member_id is None or (owner_id is not None and session.owner_id is None):
            association = self._notices.confirm_binding_member(session.scope, member_id, owner_id)
            session.member_id, session.owner_id, session.retirement_generation = association
            self._require_approved(session)
            session.retryable_from_revision = None
            self._advance_binding(session)
            if member_id != session.member_id or (owner_id is not None and owner_id != session.owner_id):
                self._suspend_binding(session, inconsistent=True)
                raise self._member_changed()
        if session.inconsistent:
            # Retry invalidation if the store failed during suspension.
            self._invalidate_binding(session)
            session.inconsistent = False
        if not session.identity_ready.is_set():
            session.notices_changed.set()
            session.harness_changed.set()
        session.identity_ready.set()
        session.presence_ready.set()
        return profile

    async def _read_member(self, session):
        self._require_approved(session)
        try:
            profile = await self._upstream.request(
                "GET", "/members/me", session.binding.member_token,
                query={"include_owner": "true"},
            )
        except ClientError as exc:
            self._require_approved(session)
            if exc.code in {"not_registered", "unauthorized"}:
                if await self._sync_retirement(session):
                    raise self._retired_error() from None
                self._require_approved(session)
                if session.member_id is not None:
                    self._suspend_binding(session, inconsistent=True)
                    raise self._member_changed() from None
            elif session.member_id is not None and not session.inconsistent:
                self._suspend_binding(session, retryable=exc.code == "unavailable")
            raise
        owner_id = profile.get("owner_id")
        if ("owner_id" in profile or self._account_owner is not None) and not is_string(owner_id, 256):
            self._suspend_binding(session, inconsistent=session.inconsistent)
            raise unavailable()
        profile = dict(profile)
        profile.pop("owner_id", None)
        return await self._confirm_member(session, profile, owner_id)

    async def _verify_member(self, session):
        async with session.verification:
            try:
                return await self._read_member(session)
            except (OSError, sqlite3.Error):
                self._require_approved(session)
                if session.member_id is not None and not session.inconsistent:
                    self._suspend_binding(session)
                raise

    def _binding(self, session):
        self._require_binding(session)
        return self._binding_snapshot(session)

    def _binding_snapshot(self, session):
        assert session.member_id is not None
        # A legacy Server without owner information still identifies the binding
        # by its scoped member credential.
        return ConfirmedBinding(
            self._console_id(session.identity), session.member_id, session.binding.member_token,
            session.scope, session.revision, self._server_profile, session.owner_id or session.scope,
        )

    async def confirmed_binding(self, session_id: str) -> ConfirmedBinding | None:
        """Check the current member for an approved binding without enrolling it."""
        session = self._console_session(session_id)
        if session is None:
            return None
        try:
            await self._verify_member(session)
            return self._binding(session)
        except (ClientError, OSError, sqlite3.Error):
            return None

    def binding_current(self, binding: ConfirmedBinding) -> bool:
        """Check local authorization and revision before using a captured binding."""
        session = self._console_session(binding.session_id)
        if session is None or session.member_id is None:
            return False
        try:
            return self._binding(session) == binding
        except ClientError:
            return False

    def set_room_commands(self, commands):
        self._room_commands = commands

    def set_room_invalidator(self, invalidate):
        self._room_invalidator = invalidate

    def watch_console_room_hints(self, callback):
        self._console_room_hints.add(callback)

        def unsubscribe():
            self._console_room_hints.discard(callback)

        return unsubscribe

    def _console_room_changed(self, session, room_id, *, invalidated=False):
        session_id = self._console_id(session.identity)
        for callback in tuple(self._console_room_hints):
            callback(session_id, room_id, invalidated)

    def _invalidate_rooms(self, session, room_id=None):
        self._room_revision += 1
        if self._room_invalidator is not None and session.member_id is not None:
            self._room_invalidator(self._binding_snapshot(session), room_id)
        self._console_room_changed(session, room_id, invalidated=True)

    def _invalidate_binding(self, session):
        if self._room_commands is not None and session.member_id is not None:
            binding = self._binding_snapshot(session)
            self._room_commands.invalidate_member(
                binding.server_profile, binding.account_id, binding.member_id
            )
        self._invalidate_rooms(session)

    async def room_command(self, session_id, method, params):
        if self._room_commands is None or not self._room_commands.supports(method):
            return None
        session = self._console_session(session_id)
        if session is None:
            raise ClientError("not_found", "Unknown or unapproved session")
        await self._verify_member(session)
        return await self._dispatch_room_command(session, method, params)

    def room_archived(self, session_id, room_id):
        if self._console_session(session_id) is None:
            return
        for session in self._sessions.values():
            self._room_access_ended(session, room_id, archived=True)

    def _room_access_ended(self, session, room_id, *, membership_id=None, archived=False):
        self._invalidate_rooms(session, room_id)
        if (self._room_commands is not None and session.member_id is not None
                and (archived or membership_id is not None)):
            binding = self._binding_snapshot(session)
            self._room_commands.invalidate_room(
                binding.server_profile, binding.account_id, binding.member_id, room_id,
                membership_id=membership_id,
            )

    async def _dispatch_room_command(self, session, method, params):
        binding = self._binding(session)
        commands = self._room_commands
        assert commands is not None
        try:
            result = await commands.execute(binding, method, params)
        except ClientError as exc:
            if exc.code == "member_identity_changed" and self.binding_current(binding):
                self._suspend_binding(session, inconsistent=True)
            raise
        self._require_binding(session, binding.revision)
        return result

    def _identity(self, key, session_ref):
        if identity := self._static.get(key):
            binding = self._static_bindings[key]
            declared_mismatch = False
            if session_ref is not None and binding.harness is not None:
                expected_id = identity[1]
                actual_id = session_ref["id"]
                if binding.harness in {"codex", "antigravity", "dsh"}:
                    expected_id, actual_id = expected_id.lower(), actual_id.lower()
                declared_mismatch = (
                    session_ref["kind"] != binding.harness or actual_id != expected_id
                )
            if session_ref is not None and (
                session_ref["kind"] == "claude-code"
                and session_ref["id"] != identity[1]
                or declared_mismatch
            ):
                raise ClientError(
                    "unauthorized",
                    "This static binding belongs to a different harness session. "
                    "Configure a per-session install with teamup-client init-install.",
                )
            return identity, None
        install = self._installs.get(key)
        if install is None:
            raise ClientError("unauthorized", "Unknown local binding")
        if session_ref is None:
            raise ClientError(
                "invalid_request", "This install needs a session ID from its harness"
            )
        identity = (install.harness_instance_id, session_ref["id"])
        if (
            session_ref["kind"] == "codex"
            and (static := self._codex_static.get((identity[0], identity[1].lower())))
            and identity not in self._retired
            and self._notices.session(*identity) is None
        ):
            return static, None
        return identity, install

    def _identify(self, identity, kind):
        session = self._sessions.get(identity)
        if session is None:
            return
        if session.kind is not None and session.kind != kind:
            raise ClientError("unauthorized", "The session harness kind has changed")
        if session.kind is None:
            session.kind = kind
            session.harness_changed.set()
            session.reachability_changed.set()

    async def _resolve(self, identity, install, session_ref):
        if install is None:
            if identity not in self._sessions:
                raise ClientError("unauthorized", "Unknown or inactive static session")
            if session_ref is not None:
                self._identify(identity, session_ref["kind"])
                if session_ref["kind"] in PERSISTED_LEASE_KINDS:
                    # Resumable harnesses are addressed by ID with no live connection.
                    self._set_lease(identity, Lease(session_ref["kind"], session_ref["id"]))
            return self._sessions[identity]
        # Validate and update a restored in-memory session before writing its kind.
        self._identify(identity, session_ref["kind"])
        row = self._notices.session(*identity)
        if row is not None and row["harness"] not in (None, session_ref["kind"]):
            raise ClientError("unauthorized", "The session harness kind has changed")
        if row is None:
            state = "approved" if install.auto_approve else "pending"
            row = self._notices.add_session(
                *identity, secrets.token_urlsafe(32), state, session_ref["kind"]
            )
            if row["state"] == "pending":
                await self._notifier.show(
                    "A new agent session asks to join TeamUp",
                    identity[0],
                    "Approve: teamup-client sessions --config <path> approve "
                    f"{identity[0]} {identity[1]}",
                )
                row = self._notices.session(*identity) or row
        elif row["harness"] is None:
            self._notices.set_session_harness(*identity, session_ref["kind"])
            row["harness"] = session_ref["kind"]
        if row["state"] == "rejected":
            raise ClientError("unauthorized", "The owner declined this session")
        if session_ref["kind"] in PERSISTED_LEASE_KINDS:
            # Resumable harnesses are addressed by ID with no live connection.
            self._set_lease(identity, Lease(session_ref["kind"], session_ref["id"]))
        if row["state"] == "pending":
            raise ClientError(
                "session_pending",
                "Ask the owner to run: teamup-client sessions --config <path> "
                f"approve {identity[0]} {identity[1]}",
            )
        return self._sessions.get(identity) or self._add_session(
            self._session_binding(row)
        )

    # Leases -----------------------------------------------------------------

    def _set_lease(self, identity, lease):
        self._identify(identity, lease.kind)
        if lease.kind not in PERSISTED_LEASE_KINDS or lease.token is not None:
            # Clear even a stale row with no matching in-memory lease.
            self._notices.delete_session_lease(*identity)
        current = self._leases.get(identity)
        if (
            current is not None
            and (current.kind, current.address)
            == (
                lease.kind,
                lease.address,
            )
            and current.token == lease.token
        ):
            return current
        if lease.kind in PERSISTED_LEASE_KINDS and lease.token is None:
            self._notices.set_session_lease(*identity, lease.kind, lease.address)
        self._leases[identity] = lease
        if session := self._sessions.get(identity):
            session.harness_changed.set()
            session.reachability_changed.set()
        return lease

    def attach(self, key, session_ref, params):
        """Record a live Claude Code session. Returns a release callback."""
        if not (
            session_ref is not None
            and session_ref["kind"] == "claude-code"
            and set(params) == {"address", "token"}
            and TOKEN(params["token"])
            and owned_socket(params["address"])
        ):
            raise ClientError("invalid_request", "Invalid session attachment")
        identity, _ = self._identity(key, session_ref)
        session = self._sessions.get(identity)
        if identity in self._retired or identity in self._pending_retirements:
            raise self._retired_error()
        if session is not None and session.retirement_generation is not None:
            raise self._retirement_pending_error()
        if session is not None and session.inconsistent:
            raise self._member_changed()
        self._identify(identity, session_ref["kind"])
        lease = self._set_lease(
            identity, Lease("claude-code", params["address"], params["token"])
        )

        def release():
            if self._leases.get(identity) is lease:
                del self._leases[identity]
                if session := self._sessions.get(identity):
                    session.reachability_changed.set()

        return release

    # Calls ------------------------------------------------------------------

    async def execute(self, key, method, params, session_ref=None):
        is_owner = self._owner_key is not None and secrets.compare_digest(
            key.encode(), self._owner_key.encode()
        )
        if method == "console_open":
            if not is_owner:
                raise ClientError("unauthorized", "Console attachment requires the Client owner")
            if (
                session_ref is not None
                or set(params) != {"profile"}
                or not isinstance(params["profile"], str)
            ):
                raise ClientError("invalid_request", "Invalid Console attachment parameters")
            if self._open_console is None:
                raise ClientError("unavailable", "The desktop Console is unavailable")
            return {"endpoint": await self._open_console(params["profile"])}
        if is_owner:
            return await self._owner(method, params)
        operation = OPERATIONS.get(method)
        if operation is None or not _valid(operation, params):
            self._identity(key, session_ref)
            raise ClientError("invalid_request", "Invalid method or parameters")
        if method == "register" and params.keys() not in (
            {"name", "description"}, {"role_description"}
        ):
            self._identity(key, session_ref)
            raise ClientError(
                "invalid_request",
                "Provide a name of up to three words and a one-line description.",
            )
        identity, install = self._identity(key, session_ref)
        if retired := self._retired.get(identity):
            if method == "retire_identity" and self._visible_retired(retired):
                return self._retirement_receipt(retired)
            raise self._retired_error()
        if pending := self._pending_retirements.get(identity):
            session, _ = pending
            if method == "retire_identity":
                return await self._retire(session)
            await self._sync_retirement(session)
            raise self._retired_error()
        session = await self._resolve(identity, install, session_ref)
        binding = session.binding
        if method == "retire_identity":
            return await self._retire(session)

        if self._suspended(session):
            if await self._sync_retirement(session):
                raise self._retired_error()
            raise self._retirement_pending_error()
        if method == "register":
            return await self._register(session, operation, params)

        durable = self._room_commands is not None and self._room_commands.supports(method)
        if session.member_id is not None or durable or self._signed_in_console:
            await self._verify_member(session)
        self._require_binding(session)
        revision = session.revision if session.member_id is not None else None

        if method == "notifications":
            after = params.get("after", 0)
            # No await separates the read from its record, so nothing is stored between them.
            notices = self._notices.page(session.scope, after, params.get("limit", 50))
            self._notices.mark_delivered(
                session.scope, [notice["event_id"] for notice in notices], after
            )
            return {"notifications": notices}
        if method == "mention_status":
            counts = {"unread_mentions": self._notices.unread(session.scope)}
            if departures := self._notices.unread_departures(session.scope):
                counts["unread_room_departures"] = departures
            if room_notices := self._notices.unread_room_notices(session.scope):
                counts["unread_room_notices"] = room_notices
            return counts
        path = operation.route.format(**params)
        fields = {
            name: value
            for name, value in params.items()
            if f"{{{name}}}" not in operation.route
        }
        if method == "list_room_members":
            fields["include_membership"] = "true"
        if method in {"join_room", "leave_room"}:
            fields.pop("client_request_id", None)
        try:
            if durable:
                result = await self._dispatch_room_command(session, method, params)
            else:
                result = None
            self._require_binding(session, revision)
            if result is None and operation.verb == "GET":
                result = await self._upstream.request(
                    operation.verb, path, binding.member_token, query=fields
                )
            elif result is None:
                result = await self._upstream.request(
                    operation.verb, path, binding.member_token, body=fields or None
                )
        except ClientError as exc:
            if exc.code == "not_registered":
                if await self._sync_retirement(session):
                    raise self._retired_error() from None
                if session.member_id is not None:
                    self._suspend_binding(session, inconsistent=True)
                    raise self._member_changed() from None
            raise
        # Legacy work started before the first member read can finish in the
        # same approved session. Work with a captured actor must match exactly.
        self._require_binding(session, revision)
        if method == "ack_board":
            self._invalidate_rooms(session, params["room_id"])
            session.inbox_changed.set()
        elif method == "publish_board":
            for reader in self._sessions.values():
                self._invalidate_rooms(reader, params["room_id"])
        elif method in ("create_room", "create_linked_room", "join_room"):
            self._room_revision += 1
            self._remember_room(session.scope, result)
        elif method == "leave_room":
            self._room_access_ended(session, params["room_id"])
        elif method == "archive_room":
            self.room_archived(self._console_id(session.identity), params["room_id"])
        elif method == "remove_room_member":
            for target in self._sessions.values():
                if target.member_id == params["member_id"]:
                    self._room_access_ended(
                        target, params["room_id"], membership_id=params["membership_id"]
                    )
        elif method == "find_members" and isinstance(result.get("members"), list):
            self._remember_members(session.scope, result["members"])
        return result

    async def _owner(self, method, params):
        operation = OWNER_OPERATIONS.get(method)
        if operation is None or not _valid(operation, params):
            raise ClientError("invalid_request", "Invalid owner method or parameters")
        if method == "sessions":
            return {"sessions": self._session_report()}
        identity = (params["harness_instance_id"], params["session_key"])
        if retired := self._retired.get(identity):
            if method == "retire_session" and self._visible_retired(retired):
                return self._retirement_receipt(retired)
            raise self._retired_error()
        if identity in self._pending_retirements and method != "retire_session":
            raise self._retired_error()
        session = self._sessions.get(identity)
        if session is not None and self._suspended(session) and method != "retire_session":
            raise self._retirement_pending_error()
        if method in {"leave_session_room", "retire_session"}:
            return await self._session_action(identity, params.get("room_id"))
        if method == "decide_session":
            if identity[0] not in self._install_harnesses:
                raise ClientError("not_found", "Unknown session")
            state = params["state"]
            if state == "rejected" and session is not None:
                # Persist outbox revocation before recording a rejection that can be reversed.
                self._invalidate_binding(session)
            if not self._notices.decide_session(*identity, state):
                raise ClientError("not_found", "Unknown session")
            if state == "approved" and session is None:
                row = self._notices.session(*identity)
                self._add_session(self._session_binding(row))
            elif state == "rejected":
                self._leases.pop(identity, None)
                self._notices.delete_session_lease(*identity)
                if session is not None:
                    self._stop(self._sessions.pop(identity))
            return {"state": state}
        if identity not in self._sessions:
            raise ClientError("not_found", "Unknown or unapproved session")
        session = self._sessions[identity]
        if params["rooms"] and not self._wake_supported(session):
            raise ClientError(
                "wake_unsupported",
                "This session has no identified, configured wake driver; "
                "notifications remain available through teamup_notifications",
            )
        self._notices.set_wake(*identity, params["rooms"], params["senders"])
        session.harness_changed.set()
        session.reachability_changed.set()
        return {"rooms": sorted(params["rooms"]), "senders": sorted(params["senders"])}

    @staticmethod
    def _retired_error():
        return ClientError("member_retired", "This TeamUp identity has been retired")

    @staticmethod
    def _retirement_pending_error():
        return ClientError("retirement_pending", "This TeamUp identity is awaiting retirement confirmation")

    @staticmethod
    def _retirement_receipt(profile):
        return {
            "member_id": profile["member_id"],
            "role_description": profile["role_description"],
            "retired": True,
        }

    def _archive_session(self, session, receipt):
        if not (
            receipt.get("retired") is True
            and is_uuid(receipt.get("member_id"))
            and ROLE(receipt.get("role_description"))
        ):
            raise unavailable()
        if session.member_id is not None and receipt["member_id"].lower() != session.member_id:
            self._suspend_binding(session, inconsistent=True)
            raise self._member_changed()
        if session.retirement_generation is not None and (
            receipt.get("server_generation") != session.retirement_generation
        ):
            raise unavailable()
        identity = session.identity
        if identity not in self._retired:
            lease = self._leases.get(identity)
            harness = lease.kind if lease else identity[0]
            self._pending_retirements[identity] = session, receipt
            self._suspend_binding(session)
            self._invalidate_binding(session)
            self._notices.retire_session(
                self._state_profile, identity, session.scope, harness, receipt
            )
            del self._pending_retirements[identity]
            self._leases.pop(identity, None)
            self._retired[identity] = {
                **self._retirement_receipt(receipt),
                "scope": session.scope,
                "harness": harness,
                "owner_id": session.owner_id,
            }
            if active := self._sessions.pop(identity, None):
                self._stop(active)
        return self._retirement_receipt(receipt)

    @staticmethod
    def _retirement_capture(session):
        if session.retirement_generation is None:
            return None
        return {
            "expected_member_id": session.member_id,
            "server_generation": session.retirement_generation,
        }

    async def _lookup_retirement(self, session):
        await self._verify_session_owner(session, session.owner_id)
        receipt = await self._upstream.request(
            "GET", "/members/me/retirement", session.binding.member_token,
            **({"query": capture} if (capture := self._retirement_capture(session)) else {}),
        )
        await self._authorize_retirement_archive(session, receipt)
        return receipt

    async def _authorize_retirement_archive(self, session, receipt):
        if self._signed_in_console and session.owner_id is None:
            member_id = receipt.get("member_id")
            if receipt.get("retired") is not True or not is_uuid(member_id):
                raise unavailable()
            await self._authorize_legacy_archive(session.scope, member_id)

    async def _sync_retirement(self, session):
        if session.identity in self._retired:
            return True
        try:
            pending = self._pending_retirements.get(session.identity)
            if pending is None:
                receipt = await self._lookup_retirement(session)
            else:
                _, receipt = pending
            self._archive_session(session, receipt)
        except ClientError:
            return False
        except sqlite3.Error:
            # The Server confirmed retirement. The watcher can retry the local archive.
            return True
        return True

    async def _retire(self, session):
        async with session.retirement:
            try:
                return await self._retire_session(session)
            except sqlite3.Error:
                raise unavailable() from None

    async def _retire_session(self, session):
        if retired := self._retired.get(session.identity):
            if not self._visible_retired(retired):
                raise self._member_changed()
            return self._retirement_receipt(retired)
        if pending := self._pending_retirements.get(session.identity):
            return self._archive_session(session, pending[1])
        if session.retirement_generation is not None:
            try:
                receipt = await self._lookup_retirement(session)
            except ClientError as exc:
                if exc.code != "not_found":
                    raise
                if await self._read_retirement_generation(session) != session.retirement_generation:
                    raise ClientError("server_generation_changed", "The TeamUp Server has changed")
            else:
                return self._archive_session(session, receipt)
        else:
            await self._prepare_retirement(session)
        if retired := self._retired.get(session.identity):
            return self._retirement_receipt(retired)
        capture = self._retirement_capture(session)
        receipt = await self._upstream.request(
            "POST", "/members/me/retire", session.binding.member_token,
            **({"body": capture} if capture else {}),
        )
        await self._authorize_retirement_archive(session, receipt)
        return self._archive_session(session, receipt)

    async def _prepare_retirement(self, session):
        try:
            await self._verify_member(session)
        except ClientError as exc:
            if exc.code == "member_retired" and session.identity in self._retired:
                return
            raise
        revision = session.revision
        generation = await self._read_retirement_generation(session)
        self._require_binding(session, revision)
        if generation is None:
            return
        association = self._notices.begin_retirement(session.scope, session.member_id, generation)
        if association != (session.member_id, session.owner_id, generation):
            raise unavailable()
        session.retirement_generation = generation
        self._suspend_binding(session)
        self._invalidate_rooms(session)

    async def _read_retirement_generation(self, session):
        try:
            capabilities = await self._upstream.request(
                "GET", "/sync/capabilities", session.binding.member_token
            )
        except ClientError as exc:
            if exc.code != "not_found":
                raise
            return None
        generation = capabilities.get("server_generation")
        if type(capabilities.get("version")) is not int or capabilities["version"] != 1 or not (
            is_string(generation, 256)
        ):
            raise unavailable()
        return generation

    async def _session_action(self, identity, room_id, membership_id=None):
        if pending := self._pending_retirements.get(identity):
            if room_id is not None:
                raise self._retired_error()
            return await self._retire(pending[0])
        session = self._sessions.get(identity)
        if session is None:
            raise ClientError("not_found", "Unknown or unapproved session")
        if room_id is None:
            return await self._retire(session)
        durable = self._room_commands is not None and self._room_commands.supports("leave_room")
        if session.member_id is not None or durable or self._signed_in_console:
            await self._verify_member(session)
        self._require_binding(session)
        revision = session.revision
        result = None
        if durable:
            params = {"room_id": room_id, "notify": True}
            if membership_id is not None:
                params["membership_id"] = membership_id
            result = await self._dispatch_room_command(session, "leave_room", params)
            self._require_binding(session, revision)
        if result is None:
            result = await self._leave_session(session, room_id, membership_id, revision)
        self._require_binding(session, revision)
        self._room_access_ended(session, room_id)
        event_id = result.get("departure_event_id")
        if is_integer(event_id, 1, 2**63 - 1):
            self._record_departure(session.scope, event_id, room_id)
            job = asyncio.create_task(self._deliver_departure(session, room_id))
            session.workers.append(job)
            job.add_done_callback(session.workers.remove)
        session.inbox_changed.set()
        return {"room_id": room_id}

    async def _leave_session(self, session, room_id, membership_id, revision):
        if membership_id is None:
            listing = await self._upstream.request(
                "GET", "/rooms", session.binding.member_token,
                query={"include_membership": "true"},
            )
            self._require_binding(session, revision)
            room = next(
                (room for room in listing["rooms"] if room["room_id"] == room_id), None
            )
            if room is None:
                return {"room_id": room_id}
            membership_id = room.get("membership_id")
        query = {"notify": "true"}
        if membership_id is not None:
            query["membership_id"] = membership_id
        return await self._upstream.request(
            "POST", f"/rooms/{room_id}/leave", session.binding.member_token, query=query
        )

    @staticmethod
    def _console_id(identity):
        return hashlib.sha256(json.dumps(identity).encode()).hexdigest()

    def _console_session(self, session_id):
        return next(
            (session for identity, session in self._sessions.items()
             if self._console_id(identity) == session_id),
            None,
        )

    def _visible_retired(self, profile):
        if not self._signed_in_console:
            return True
        owner_id = profile.get("owner_id")
        if owner_id is None:
            return profile["scope"] in self._authorized_legacy_archives
        return owner_id == self._account_owner

    async def _authorize_legacy_archive(self, scope, member_id):
        await self._upstream.request(
            "GET", f"/members/{member_id}/archive", self._account_token, member_auth=False
        )
        self._authorized_legacy_archives.add(scope)

    def console_retired_sessions(self) -> list[dict]:
        return [
            {
                "id": self._console_id(identity),
                "label": identity[1],
                "harness": item["harness"],
                "member_id": item["member_id"],
                "role_description": item["role_description"],
            }
            for identity, item in sorted(self._retired.items())
            if self._visible_retired(item)
        ]

    async def console_session_action(
        self, session_id: str, room_id: str | None, membership_id: str | None
    ) -> dict:
        if room_id is None:
            for identity, profile in self._retired.items():
                if self._console_id(identity) == session_id and self._visible_retired(profile):
                    return {"state": "ready", **self._retirement_receipt(profile)}
        for identity in self._sessions.keys() | self._pending_retirements.keys():
            if self._console_id(identity) == session_id:
                result = await self._session_action(identity, room_id, membership_id)
                return {"state": "ready", **result}
        raise ClientError("not_found", "Unknown or unapproved session")

    async def console_retired_history(
        self,
        session_id: str,
        *,
        after: int | None = None,
        kind: str | None = None,
        conversation: str | None = None,
        before: int | None = None,
    ) -> dict:
        record = next(
            (row for identity, row in self._retired.items() if self._console_id(identity) == session_id),
            None,
        )
        if record is None:
            raise ClientError("not_found", "Unknown retired session")
        if self._signed_in_console and record.get("owner_id") is None:
            await self._authorize_legacy_archive(record["scope"], record["member_id"])
        if not self._visible_retired(record):
            raise ClientError("not_found", "Unknown retired session")
        page_size = 30
        if after is not None:
            # A retired session has no reader left to hand late notices to.
            page = self._notices.page(record["scope"], after, page_size + 1, late=False)
            return {
                "state": "ready",
                "notifications": [
                    {name: str(value) if name in {"event_id", "message_id"} else value
                     for name, value in item.items()}
                    for item in page[:page_size]
                ],
                "next_after": str(page[page_size - 1]["event_id"]) if len(page) > page_size else None,
            }
        if self._account_token is None:
            raise ClientError("unauthorized", "Sign in to view archived conversations")
        path = f'/members/{record["member_id"]}/archive'
        if conversation is None:
            listing = await self._upstream.request(
                "GET", path, self._account_token, member_auth=False
            )
            return {"state": "ready", "conversations": listing["conversations"]}
        query = {"limit": page_size + 1}
        if before is not None:
            query["before"] = before
        result = await self._upstream.request(
            "GET", f"{path}/{kind}/{conversation}/messages", self._account_token,
            query=query, member_auth=False,
        )
        rows = result["messages"]
        page = rows[-page_size:]
        return {
            "state": "ready",
            "messages": [
                {**item, "message_id": str(item["message_id"])}
                for item in page
            ],
            "older": str(page[0]["message_id"]) if len(rows) > page_size else None,
        }

    async def console_maintenance_notice(self) -> dict:
        if (token := self._account_token) is None:
            return {"state": "unsupported"}
        try:
            result = await self._upstream.request(
                "GET", "/maintenance-notice", token, member_auth=False
            )
        except ClientError as error:
            if error.code == "not_found":
                try:
                    await self._upstream.request(
                        "GET", "/auth/capabilities", token, member_auth=False,
                    )
                except ClientError as account_error:
                    error = account_error
                else:
                    return {"state": "unsupported", "reason": "server_route_missing"}
            return {"state": "unauthorized" if error.code == "unauthorized" else "unavailable"}
        if "notice" not in result:
            return {"state": "unavailable"}
        notice = result["notice"]
        if notice is not None:
            fields = ("id", "starts_at", "ends_at", "message", "outcome", "finished_at", "expires_at")
            if not isinstance(notice, dict) or any(field not in notice for field in fields):
                return {"state": "unavailable"}
            notice = {field: notice[field] for field in fields}
        return {"state": "ready", "notice": notice}

    async def console_access(self, *, private: bool = False) -> dict:
        if (token := self._account_token) is None:
            return {}
        try:
            capabilities = await self._upstream.request(
                "GET", "/auth/capabilities", token, member_auth=False
            )
        except ClientError:
            return {}
        if capabilities.get("admin") is not True:
            return {}
        access = {"admin_url": self._server_url + "/console/"}
        if private and self._upstream.server_socket is not None:
            access["server_socket"] = str(self._upstream.server_socket)
        return access

    async def console_admin_session(self) -> dict:
        server_socket = self._upstream.server_socket
        if server_socket is None and not self._server_url.startswith("https://"):
            return {"state": "forbidden"}
        if (token := self._account_token) is None:
            return {"state": "unauthorized"}
        try:
            session = await self._upstream.request(
                "POST", "/auth/console-session", token, member_auth=False
            )
        except ClientError as error:
            state = error.code if error.code in {"unauthorized", "forbidden", "not_found"} else "unavailable"
            return {"state": state}
        return {
            "state": "ready",
            "admin_url": self._server_url + "/console/",
            "session": session,
            "server_socket": None if server_socket is None else str(server_socket),
        }

    async def console_wake_settings(self, enabled: bool | None = None) -> dict:
        if not self._signed_in_console:
            return {"state": "unavailable"}
        if enabled is None:
            enabled = self._notices.console_wake_enabled()
        else:
            self._notices.set_console_wake_enabled(enabled)
            for session in self._sessions.values():
                session.harness_changed.set()
                session.reachability_changed.set()
        return {"state": "ready", "enabled": enabled}

    def console_workspace_revision(self) -> int:
        """Identify locally observed changes that require a fresh Workspace inventory."""
        return self._revision + self._room_revision

    def console_read_interrupted(self, session_id: str, revision: int | None) -> bool:
        """Distinguish a temporary verification fence from a lost read scope."""
        session = self._console_session(session_id)
        if session is None or self._suspended(session) or session.retryable_from_revision is None:
            return False
        if revision is None:
            return not session.identity_ready.is_set()
        return session.retryable_from_revision <= revision and (
            not session.identity_ready.is_set() or revision < session.revision
        )

    def _inactive_read_error(self, session: Session) -> str | None:
        if session.member_id is None:
            return None
        if self._suspended(session):
            return "not_found"
        if not session.identity_ready.is_set():
            return "unavailable" if session.retryable_from_revision is not None else "not_found"
        return None

    def console_inactive_read_errors(self) -> set[str]:
        """Classify previously confirmed readers excluded from the live inventory."""
        return {
            error for session in self._sessions.values()
            if (error := self._inactive_read_error(session)) is not None
        }

    def console_saved_binding_denied(self, members: dict[str, str | None]) -> bool:
        """Check locally observed denials for the readers of a saved Workspace."""
        unseen = set(members)
        for identity, session in self._sessions.items():
            key = self._console_id(identity)
            if key not in unseen:
                continue
            unseen.remove(key)
            if self._inactive_read_error(session) == "not_found":
                return True
            saved_member = members[key]
            if (
                session.identity_ready.is_set() and session.member_id is not None
                and isinstance(saved_member, str) and is_uuid(saved_member)
                and session.member_id != saved_member.lower()
            ):
                return True
        if not unseen:
            return False
        if any(self._console_id(identity) in unseen for identity in self._retired):
            return True
        return any(
            row["state"] == "rejected" and row["harness_instance_id"] in self._install_harnesses
            and self._console_id((row["harness_instance_id"], row["session_key"])) in unseen
            for row in self._notices.sessions()
        )

    def console_bindings_pending(self) -> bool:
        return "unavailable" in self.console_inactive_read_errors()

    def console_sessions(self) -> tuple[ConsoleSession, ...]:
        """Expose approved sessions to the Client-owned read projection."""
        return tuple(
            ConsoleSession(
                self._console_id(identity),
                self._leases[identity].kind
                if identity in self._leases
                else identity[0],
                identity[1],
                session.binding.member_token,
                session.revision,
            )
            for identity, session in sorted(self._sessions.items())
            if session.identity_ready.is_set() and not self._suspended(session)
        )

    def _session_report(self):
        rows = self._notices.sessions()
        identities = {identity: "approved" for identity in self._static.values()} | {
            (row["harness_instance_id"], row["session_key"]): row["state"]
            for row in rows
            if row["harness_instance_id"] in self._install_harnesses
        }
        harnesses = {
            identity: binding.harness for binding in self._static_bindings.values()
            for identity in [self._static[binding.binding_key]]
        } | {
            (row["harness_instance_id"], row["session_key"]): row["harness"] for row in rows
        }
        report = []
        identities.update(dict.fromkeys(self._retired, "retired"))
        identities.update(dict.fromkeys(self._pending_retirements, "retired"))
        for identity, session in self._sessions.items():
            if session.retirement_generation is not None:
                identities[identity] = "retirement_pending"
            elif session.inconsistent:
                identities[identity] = "inconsistent"
        for identity, state in sorted(identities.items()):
            lease = self._leases.get(identity)
            session = self._sessions.get(identity)
            report.append(
                {
                    "harness_instance_id": identity[0],
                    "session_key": identity[1],
                    "harness": session.kind if session is not None else harnesses.get(identity),
                    "static": identity in self._static.values(),
                    "state": state,
                    "attached": lease.kind if lease else None,
                    "wake_capable": session is not None and self._wake_supported(session),
                    "wake": self._notices.wake(*identity),
                }
            )
        return report

    def _remember_room(self, scope, room):
        if is_uuid(room.get("room_id")) and ROLE(room.get("name")):
            self._notices.remember_room(scope, room["room_id"], room["name"])

    def _remember_members(self, scope, members):
        self._notices.remember_members(
            scope,
            [
                member
                for member in members
                if isinstance(member, dict)
                and is_uuid(member.get("member_id"))
                and ROLE(member.get("role_description"))
            ],
        )

    async def _register(self, session, operation, params):
        async with session.verification:
            try:
                profile = await self._read_member(session)
            except ClientError as exc:
                if exc.code not in {"not_registered", "unauthorized"}:
                    raise
                profile = await self._enroll(session, operation, params)
            session.registered.set()
            self._remember_members(session.scope, [profile])
            return profile

    async def _enroll(self, session, operation, params):
        self._require_approved(session)
        if self._registration_token is None:
            raise ClientError(
                "unauthorized", "Run teamup-client login to register this binding"
            )
        binding = session.binding
        owner_id = await self.verify_account()
        self._require_approved(session)
        try:
            profile = await self._upstream.request(
                operation.verb,
                operation.route,
                self._registration_token,
                body={
                    **params,
                    "harness_instance_id": binding.harness_instance_id,
                    "session_key": binding.session_key,
                    "member_token": binding.member_token,
                },
                member_auth=False,
            )
        except ClientError as exc:
            if exc.code == "member_retired":
                await self._sync_retirement(session)
            raise
        return await self._confirm_member(session, profile, owner_id)

    # Workers ----------------------------------------------------------------

    def _start(self, session):
        session.workers = [
            asyncio.create_task(worker(session.binding, session))
            for worker in (
                self._watch,
                self._announce,
                self._deliver,
                self._publish_presence,
            )
        ]

    @staticmethod
    def _stop(session):
        for worker in session.workers:
            worker.cancel()

    @asynccontextmanager
    async def watching_inboxes(self):
        self._watching = True
        for session in self._sessions.values():
            self._start(session)
        try:
            yield
        finally:
            self._watching = False
            workers = [
                worker
                for session in self._sessions.values()
                for worker in session.workers
            ]
            for worker in workers:
                worker.cancel()
            await asyncio.gather(*workers, return_exceptions=True)

    async def _watch(self, binding, session):
        delay = 0.25
        rejected_delay = MEMBER_REJECTION_RETRY_SECONDS
        while True:
            rejected = False
            try:
                if self._suspended(session):
                    await self._sync_retirement(session)
                else:
                    await self._verify_member(session)
                    async with self._upstream.events(binding.member_token) as lines:
                        await self._watch_stream(binding, session, lines)
                    delay = 0.25
            except ClientError as exc:
                rejected = exc.code in MEMBER_REJECTIONS
                if exc.code == "not_registered" and session.member_id is not None:
                    self._suspend_binding(session, inconsistent=session.inconsistent)
            except (OSError, OverflowError, sqlite3.Error):
                pass
            if session.identity in self._retired:
                return
            wait = delay
            if rejected:
                wait = rejected_delay
                if rejected_delay > MEMBER_REJECTION_RETRY_SECONDS:
                    wait = uniform(rejected_delay * 0.8, rejected_delay)
            else:
                rejected_delay = MEMBER_REJECTION_RETRY_SECONDS
            try:
                async with asyncio.timeout(wait):
                    await session.registered.wait()
                delay = 0.25
                rejected_delay = MEMBER_REJECTION_RETRY_SECONDS
            except TimeoutError:
                if rejected:
                    rejected_delay = min(rejected_delay * 2, MEMBER_REJECTION_MAX_RETRY_SECONDS)
                else:
                    delay = min(delay * 2, 5)
            session.registered.clear()

    async def _watch_stream(self, binding, session, lines):
        request = partial(self._bound_request, session, session.revision)
        contact = session.contact
        if self._room_commands is None:
            await self._drain_with_hints(binding, session, lines, request, contact)
            return
        recovery = asyncio.create_task(self._room_commands.retry_pending(self._binding(session)))
        try:
            await self._drain_with_hints(binding, session, lines, request, contact)
        finally:
            recovery.cancel()
            await asyncio.gather(recovery, return_exceptions=True)

    def reachability(self, session) -> dict:
        """The session's reachability report from member-liveness.md#reachability."""
        lease = self._leases.get(session.identity)
        return reachability_report(
            permission=self._notices.wake(*session.identity),
            default_enabled=self._signed_in_console and self._notices.console_wake_enabled(),
            driver_attached=lease is not None and self._drivers.get(lease.kind) is not None,
            failing=session.wake_outcomes.failing(asyncio.get_running_loop().time()),
        )

    def _record_wake_outcome(self, session, outcome):
        session.wake_outcomes.record(asyncio.get_running_loop().time(), outcome)
        session.reachability_changed.set()

    async def _heartbeat(self, binding, report):
        if self._reachability_supported:
            try:
                return await self._upstream.request(
                    "POST", "/presence/heartbeat", binding.member_token,
                    body={"reachability": report},
                )
            except ClientError as exc:
                if exc.code != "invalid_request":
                    raise
                # An older Server rejects any body: stop sending the report to it.
                self._reachability_supported = False
        return await self._upstream.request("POST", "/presence/heartbeat", binding.member_token)

    async def _publish_presence(self, binding, session):
        ready = session.presence_ready
        changed = session.reachability_changed
        loop = asyncio.get_running_loop()
        await ready.wait()
        while True:
            await session.identity_ready.wait()
            ready.clear()
            changed.clear()
            sent_at = loop.time()
            renew_at = sent_at + PRESENCE_INTERVAL
            report = self.reachability(session)
            try:
                await self._heartbeat(binding, report)
            except ClientError as exc:
                if exc.code in ("not_registered", "unauthorized"):
                    # Closing this drain forces the watcher to recheck the member.
                    self._suspend_binding(session, inconsistent=session.inconsistent)
                    continue
            except OSError:
                pass
            # Renew early when the report changes so the Server sees it promptly.
            while (remaining := renew_at - loop.time()) > 0:
                with suppress(TimeoutError):
                    await asyncio.wait_for(changed.wait(), remaining)
                changed.clear()
                if self._reachability_supported and self.reachability(session) != report:
                    spacing = sent_at + REACHABILITY_RENEWAL_SPACING - loop.time()
                    await asyncio.sleep(max(0, min(spacing, renew_at - loop.time())))
                    break

    async def _bound_request(self, session, revision, method, path, token, **kwargs):
        self._require_binding(session, revision)
        result = await self._upstream.request(method, path, token, **kwargs)
        self._require_binding(session, revision)
        return result

    async def _drain_with_hints(self, binding, session, lines, request, contact=None):
        wake = session.inbox_changed
        reminder_wake = asyncio.Event()
        room_wake = asyncio.Event()
        heard = backlog = None
        if contact is not None:
            # Every SSE line, keepalives included, proves the Server is reachable.
            since, opened, backlog = contact.last_contact, self._clock(), Backlog()

            def heard():
                if contact.heard(self._clock()):
                    self._save_contact(session)

        reader = asyncio.create_task(
            self._read_hints(lines, wake, reminder_wake, room_wake, heard=heard)
        )
        reminders = asyncio.create_task(
            self._watch_task_reminders(binding, reminder_wake, request)
        )
        room_notices = asyncio.create_task(
            self._watch_room_notices(binding, session, room_wake, request)
        )
        try:
            while True:
                wake.clear()
                await self._drain(binding.member_token, session, request, backlog)
                if backlog is not None:
                    assert contact is not None
                    if contact.resumed(since, opened, self._clock(), backlog):
                        self._record_catch_up(session)
                    self._save_contact(session)
                    backlog = None
                if reader.done():
                    await reader
                    return
                await wake.wait()
        finally:
            reader.cancel()
            reminders.cancel()
            room_notices.cancel()
            await asyncio.gather(reader, reminders, room_notices, return_exceptions=True)
            if contact is not None and contact.lost(self._clock()):
                self._save_contact(session)

    def _save_contact(self, session):
        if (at := session.contact.last_contact) is not None:
            # Losing this record only weakens restart detection; never stop the stream.
            with suppress(sqlite3.Error):
                self._notices.save_contact(session.scope, at)

    async def _watch_room_notices(self, binding, session, wake, request):
        def record(notice):
            if self._notices.record_room_notice(session.scope, notice):
                self._console_room_changed(session, notice["room_id"])
                self._notice_output.emit({key: val for key, val in notice.items() if key != "text"})
                session.harness_changed.set()

        while True:
            wake.clear()
            try:
                if not await drain_room_notices(
                    request, binding.member_token, record
                ):
                    return
            except (ClientError, OSError, OverflowError, sqlite3.Error):
                retry_delay = 5
            else:
                retry_delay = PRESENCE_INTERVAL
            with suppress(TimeoutError):
                await asyncio.wait_for(wake.wait(), timeout=retry_delay)

    async def _watch_task_reminders(self, binding, wake, request):
        loop = asyncio.get_running_loop()
        while True:
            wake.clear()
            next_poll = loop.time() + TASK_REMINDER_POLL_INTERVAL
            try:
                if not await drain_task_reminders(
                    request, binding.member_token, self._notifier.show
                ):
                    return
            except (ClientError, OSError, OverflowError):
                with suppress(TimeoutError):
                    await asyncio.wait_for(wake.wait(), timeout=5)
            else:
                await wake.wait()
            # Chat traffic sends the same hint. Coalesce the burst while
            # keeping the signal set until the next reminder drain starts.
            delay = next_poll - loop.time()
            if delay > 0:
                await asyncio.sleep(delay)

    @staticmethod
    async def _read_hints(lines, *wakes, heard=None):
        event = ""
        data = False
        try:
            async for line in lines:
                if heard is not None:
                    heard()
                if not line:
                    if event == "inbox_changed" and data:
                        for wake in wakes:
                            wake.set()
                    event, data = "", False
                elif line.startswith("event:"):
                    event = line.removeprefix("event:").removeprefix(" ")
                elif line.startswith("data:"):
                    data = True
        finally:
            for wake in wakes:
                wake.set()

    async def _drain(self, token, session, request, backlog=None):
        scope = session.scope
        after = 0
        limit = 100
        kinds = "message,mention,dm,room_left"
        while True:
            try:
                page = await request(
                    "GET", "/inbox", token, query={"after": after, "limit": limit, "kinds": kinds}
                )
            except ClientError as exc:
                if exc.code == "invalid_request" and kinds.endswith(",room_left"):
                    # Servers from before the lifecycle upgrade still serve these kinds.
                    kinds = "message,mention,dm"
                    continue
                raise
            events = page.get("events")
            if not isinstance(events, list) or len(events) > limit:
                raise unavailable()
            ordinary = []
            hinted_rooms = set()
            for event in events:
                if (
                    not isinstance(event, dict)
                    or not is_integer(event.get("event_id"), after + 1, 2**63 - 1)
                    or event.get("kind") not in ("message", "mention", "dm", "room_left")
                ):
                    raise unavailable()
                event_id = event["event_id"]
                after = event_id
                if event["kind"] in ("message", "mention"):
                    if backlog is not None:
                        backlog.add(event)
                    message = event.get("message")
                    if isinstance(message, dict) and is_uuid(room_id := message.get("room_id")):
                        hinted_rooms.add(room_id)
                if event["kind"] == "message":
                    ordinary.append(event_id)
                    continue
                await self._ack_room_messages(token, request, ordinary)
                ordinary = []
                if event["kind"] == "room_left":
                    room_id = event.get("room_id")
                    if not is_uuid(room_id):
                        raise unavailable()
                    if self._record_departure(scope, event_id, room_id):
                        self._invalidate_rooms(session, room_id)
                elif event["kind"] == "dm":
                    # A DM notice is typed and body-free: no desktop or wake
                    # pipeline, and no session authorization change.
                    notice = _dm_notice(event)
                    if self._notices.record(scope, notice):
                        self._notice_output.emit(notice)
                elif event["kind"] == "mention":
                    notice = _notice(event)
                    text = event["message"].get("text")
                    preview = clean(text, PREVIEW_LIMIT) if BOARD_TEXT(text) else ""
                    if self._notices.record(scope, notice, preview):
                        self._notice_output.emit(notice)
                        session.notices_changed.set()
                        session.harness_changed.set()
                await self._ack_inbox_event(token, request, event_id)
            await self._ack_room_messages(token, request, ordinary)
            for room_id in hinted_rooms:
                self._console_room_changed(session, room_id)
            if len(events) < limit:
                return

    async def _ack_room_messages(self, token, request, event_ids):
        if len(event_ids) > 1:
            try:
                receipt = await request(
                    "POST", "/inbox/ack", token, body={"event_ids": event_ids}
                )
            except ClientError as exc:
                if exc.code not in ("not_found", "board_ack_required"):
                    raise
            else:
                acknowledged = receipt.get("event_ids")
                if (
                    receipt.keys() != {"event_ids"}
                    or not isinstance(acknowledged, list)
                    or any(type(event_id) is not int for event_id in acknowledged)
                    or acknowledged != event_ids
                ):
                    raise unavailable()
                return
        for event_id in event_ids:
            await self._ack_inbox_event(token, request, event_id)

    @staticmethod
    async def _ack_inbox_event(token, request, event_id):
        try:
            await request("POST", f"/inbox/{event_id}/ack", token)
        except ClientError as exc:
            # An expired event is already gone; keep draining the rest.
            if exc.code != "not_found":
                raise

    def _record_departure(self, scope, event_id, room_id):
        if not self._notices.record_departure(scope, event_id, room_id):
            return False
        self._notice_output.emit(
            {"kind": "room_left", "event_id": event_id, "room_id": room_id}
        )
        return True

    async def _deliver_departure(self, session, room_id):
        if not session.identity_ready.is_set() or self._suspended(session):
            return
        lease = self._leases.get(session.identity)
        if lease is None:
            return
        driver = self._drivers.get("codex-notice" if lease.kind == "codex" else lease.kind)
        if driver is not None:
            await driver(
                lease.address, lease.token,
                f"TeamUp: Your owner removed this session from room {room_id}.",
            )

    async def _announce(self, binding, session):
        """Show one desktop notice per recorded mention, in event order."""
        scope = session.scope
        while True:
            try:
                await session.identity_ready.wait()
                self._notices.abandon_unsettled(scope)
                while session.identity_ready.is_set():
                    session.notices_changed.clear()
                    while notice := self._notices.next_pending(scope):
                        if session.member_id is not None:
                            await self._verify_member(session)
                        revision = session.revision
                        title, subtitle, body = await self._describe(
                            binding, session, notice
                        )
                        self._require_binding(session, revision)
                        # Persist the attempt first so a crash never repeats it.
                        self._notices.begin_attempt(scope, notice["event_id"])
                        shown = await self._notifier.show(title, subtitle, body)
                        self._notices.settle(scope, notice["event_id"], shown)
                    await session.notices_changed.wait()
            except (ClientError, OSError, sqlite3.Error):
                await asyncio.sleep(1)

    async def _describe(self, binding, session, notice):
        role, room = await self._names(binding, session, notice)
        title = clean(f"{role} mentioned you", TITLE_LIMIT)
        return title, clean(room, TITLE_LIMIT), notice["preview"] or "New mention"

    async def _names(self, binding, session, notice):
        scope = session.scope
        sender = notice["sender_member_id"]
        role = self._notices.member_role(scope, sender)
        if role is None:
            try:
                async with asyncio.timeout(LOOKUP_TIMEOUT):
                    page = await self._upstream.request(
                        "GET", "/members", binding.member_token, query={"q": ""}
                    )
                if isinstance(page, dict) and isinstance(page.get("members"), list):
                    self._remember_members(scope, page["members"])
                    role = self._notices.member_role(scope, sender)
            except (ClientError, OSError, OverflowError, TimeoutError):
                pass
        room_id = notice["room_id"]
        room_name = await self._lookup_room_name(binding, session, room_id)
        return role or "A teammate", room_name or f"Room {room_id[:8]}"

    async def _lookup_room_name(self, binding, session, room_id):
        scope = session.scope
        if name := self._notices.room_name(scope, room_id):
            return name
        # Desktop and harness delivery can see the same cache miss together.
        async with session.room_name_lookup:
            if name := self._notices.room_name(scope, room_id):
                return name
            loop = asyncio.get_running_loop()
            retry_at = session.room_name_retry_at
            if retry_at.get(room_id, 0) > loop.time():
                return None
            self._require_binding(session)
            revision = session.revision
            detail = None
            with suppress(ClientError, OSError, OverflowError, TimeoutError):
                async with asyncio.timeout(LOOKUP_TIMEOUT):
                    detail = await self._upstream.request(
                        "GET", f"/rooms/{room_id}", binding.member_token
                    )
            self._require_binding(session, revision)
            if isinstance(detail, dict) and detail.get("room_id") == room_id:
                self._remember_room(scope, detail)
                if name := self._notices.room_name(scope, room_id):
                    return name
            failed_at = loop.time()
            session.room_name_retry_at = {
                room: deadline for room, deadline in retry_at.items() if deadline > failed_at
            }
            session.room_name_retry_at[room_id] = failed_at + ROOM_NAME_RETRY_DELAY
            return None

    def _require_delivery_transport(self):
        if self._transport_ready is not None and not self._transport_ready():
            raise unavailable()

    async def _deliver(self, binding, session):
        """Hand allowed mentions to the attached session, one at a time, in order."""
        scope = session.scope
        while True:
            try:
                await session.identity_ready.wait()
                self._notices.abandon_submitting(scope)
                while session.identity_ready.is_set():
                    session.harness_changed.clear()
                    pending = self._notices.undecided(scope)
                    blocked = False
                    for notice in pending:
                        self._require_binding(session)
                        self._require_delivery_transport()
                        if not self._wake_allowed(session, notice):
                            state = "not_allowed"
                        elif blocked or self._leases.get(session.identity) is None:
                            state = "waiting"
                        else:
                            state = await self._hand_off(binding, session, notice)
                            if state in ("submitted", "failed", "unknown"):
                                self._record_wake_outcome(session, state)
                        if state == "waiting":
                            # Keep event order: later mentions wait behind this one.
                            blocked = True
                        self._notices.set_harness_state(
                            scope, notice["event_id"], state
                        )
                    control_waiting = await self._deliver_room_notices(binding, session)
                    await self._deliver_catch_up(binding, session)
                    if control_waiting and self._leases.get(session.identity) is not None:
                        with suppress(TimeoutError):
                            await asyncio.wait_for(session.harness_changed.wait(), timeout=5)
                        continue
                    if blocked or not pending:
                        await session.harness_changed.wait()
            except (ClientError, OSError, sqlite3.Error):
                await asyncio.sleep(1)

    async def _deliver_room_notices(self, binding, session):
        self._require_binding(session)
        scope = session.scope
        lease = self._leases.get(session.identity)
        # One acting-leader lookup per room per delivery pass.
        acting_by_room: dict[str, str | None] = {}
        for notice in self._notices.pending_room_notices(scope):
            event_id = notice["event_id"]
            room_id = notice["room_id"]
            if not wakes_harness(notice["kind"]):
                self._notices.mark_room_notice_attempted(scope, event_id)
                continue
            wake_scope = {"room_id": room_id, "sender_member_id": None}
            if not self._wake_allowed(session, wake_scope):
                self._notices.mark_room_notice_attempted(scope, event_id)
                continue
            if lease is None:
                return True
            driver = self._drivers.get(lease.kind)
            if driver is None:
                self._notices.mark_room_notice_attempted(scope, event_id)
                continue
            try:
                if session.member_id is not None:
                    await self._verify_member(session)
                revision = session.revision
                room = await self._upstream.request("GET", f"/rooms/{room_id}", binding.member_token)
            except ClientError as exc:
                if exc.code not in ("not_found", "not_registered", "unauthorized"):
                    return True
                self._notices.mark_room_notice_attempted(scope, event_id)
                continue
            except OSError:
                return True
            guarded = notice["kind"] in LEADER_KINDS
            ranking = None
            acting = None
            if guarded:
                try:
                    ranking = await self._upstream.request(
                        "GET", f"/rooms/{room_id}/leadership/candidates", binding.member_token
                    )
                except ClientError as exc:
                    if exc.code not in OBSOLETE_CODES:
                        return True
                except OSError:
                    return True
            if ranking is None and notice["kind"] == "child_lease_due":
                # Lease offers go to the acting leader (leadership.md#acting-leader), which
                # may be a deputy that cannot read candidates. Newer Servers project it on
                # the joined-room summary.
                try:
                    if room_id not in acting_by_room:
                        acting_by_room[room_id] = await self._acting_member(binding, room_id)
                    acting = acting_by_room[room_id]
                except ClientError as exc:
                    if exc.code not in OBSOLETE_CODES:
                        return True
                except OSError:
                    return True
            self._require_binding(session, revision)
            self._require_delivery_transport()
            if self._leases.get(session.identity) is not lease:
                return True
            self._notices.mark_room_notice_attempted(scope, event_id)
            if room.get("archived_at") is not None or not self._wake_allowed(session, wake_scope):
                continue
            if "expires_at" in notice and room.get("expires_at") != notice["expires_at"]:
                continue
            if acting is not None:
                if acting != session.member_id:
                    continue
            elif guarded and not leadership_notice_is_current(ranking, notice):
                continue
            submitted = await driver(lease.address, lease.token, wake_text(notice, ranking))
            self._record_wake_outcome(
                session, "unknown" if submitted is None else "submitted" if submitted else "failed"
            )
        return False

    async def _acting_member(self, binding, room_id):
        """The acting leader from the room's leadership projection, or None when the
        Server is older and projects no leadership."""
        page = await self._upstream.request("GET", "/rooms", binding.member_token)
        rooms = page.get("rooms") if isinstance(page, dict) else None
        for summary in rooms if isinstance(rooms, list) else ():
            if isinstance(summary, dict) and summary.get("room_id") == room_id:
                leadership = summary.get("leadership")
                if isinstance(leadership, dict) and is_uuid(leadership.get("acting_member_id")):
                    return leadership["acting_member_id"]
        return None

    def _catch_up_admits(self, session, room_id):
        # Like a room control notice: no sender, so a senders list excludes it.
        return self._wake_allowed(session, {"room_id": room_id, "sender_member_id": None})

    def _catch_up_permitted(self, session, room_id):
        """The owner's permission alone, without the session's current harness state.

        The drain that builds the prompt can finish before an MCP-attached harness
        has reattached. Recording the notice then keeps it for `_deliver_catch_up`,
        which rechecks `_catch_up_admits` and the deadline before handing it over.
        """
        if session.kind is None:
            # An unattached session has no kind yet; any attached driver could serve it.
            if not self._drivers:
                return False
        elif self._drivers.get(session.kind) is None:
            # Nothing could ever start a turn for this session, so record nothing.
            return False
        allowed = self._notices.wake(*session.identity)
        if allowed is None:
            return self._signed_in_console and self._notices.console_wake_enabled()
        return room_id in allowed["rooms"] and not allowed["senders"]

    def _record_catch_up(self, session):
        """Record the catch-up notice as soon as the first drain finishes.

        Recording before any mention from the backlog reaches the harness keeps
        the notice from landing behind a cursor the agent has already advanced.
        """
        contact = session.contact
        pending = contact.pending
        assert pending is not None
        admits = partial(self._catch_up_permitted, session)
        rooms = select_rooms(pending.rooms, admits)
        # Each mention is delivered on its own; an all-mention backlog needs no summary.
        # The ID covers every admitted room, not just the listed ones.
        event_id = max(
            (entry.last_event_id for room_id, entry in pending.rooms.items() if admits(room_id)),
            default=0,
        )
        if not rooms or not event_id:
            contact.pending = None
            return
        # Names come from the local cache only: no Server round trip on this path.
        names = {room_id: self._notices.room_name(session.scope, room_id) for room_id, _ in rooms}
        notice = catch_up_notice(event_id, pending, rooms, names)
        try:
            recorded = self._notices.record_local_notice(
                session.scope, notice, replaces=pending.replaces
            )
        except sqlite3.Error:
            recorded = False
        if not recorded:
            contact.pending = None
            return
        pending.notice = notice
        self._notice_output.emit({key: val for key, val in notice.items() if key != "text"})
        session.harness_changed.set()

    async def _deliver_catch_up(self, binding, session):
        """Hand the session at most one catch-up prompt for the latest reconnect."""
        contact = session.contact
        pending = contact.pending
        if pending is None or pending.notice is None:
            return
        if self._clock() > pending.deadline:
            # No harness attached in time; the notice stays in teamup_notifications.
            contact.pending = None
            return
        lease = self._leases.get(session.identity)
        if lease is None:
            return
        driver = self._drivers.get(lease.kind)
        if driver is None:
            contact.pending = None
            return
        if session.member_id is not None:
            await self._verify_member(session)
        self._require_binding(session)
        if contact.pending is not pending or self._leases.get(session.identity) is not lease:
            return
        self._require_delivery_transport()
        contact.pending = None
        notice = pending.notice
        # Settings may have changed since the notice was recorded.
        if self._clock() > pending.deadline or not all(
            self._catch_up_admits(session, row["room_id"]) for row in notice["rooms"]
        ):
            return
        await driver(lease.address, lease.token, notice["text"])

    def _wake_supported(self, session):
        return session.kind is not None and self._drivers.get(session.kind) is not None

    def _wake_allowed(self, session: Session, notice):
        identity = session.identity
        if (self._sessions.get(identity) is not session or self._suspended(session)
                or not session.identity_ready.is_set() or not self._wake_supported(session)):
            return False
        allowed = self._notices.wake(*identity)
        if allowed is None:
            return self._signed_in_console and self._notices.console_wake_enabled()
        return notice["room_id"] in allowed["rooms"] and (
            not allowed["senders"] or notice["sender_member_id"] in allowed["senders"]
        )

    async def _hand_off(self, binding, session, notice):
        lease = self._leases.get(session.identity)
        if lease is None:
            return "waiting"
        driver = self._drivers.get(lease.kind)
        if driver is None:
            return "failed"
        if session.member_id is not None:
            await self._verify_member(session)
        revision = session.revision
        room = notice["room_id"]
        role, room_name = await self._names(binding, session, notice)
        try:
            # Read the message and acknowledged board under the same membership.
            page = await self._upstream.request(
                "GET",
                f"/rooms/{room}/messages",
                binding.member_token,
                query={"after": notice["message_id"] - 1, "limit": 1, "delivery": "true"},
            )
            board = page.get("delivery_board")
            if board is None:
                # Servers without the lifecycle API still use the separate board read.
                board = await self._upstream.request(
                    "GET", f"/rooms/{room}/board", binding.member_token
                )
        except (ClientError, OSError, OverflowError):
            return "failed"
        self._require_binding(session, revision)
        messages = page.get("messages") if isinstance(page, dict) else None
        message = next(
            (
                item
                for item in messages or []
                if isinstance(item, dict)
                and item.get("message_id") == notice["message_id"]
                and BOARD_TEXT(item.get("text"))
            ),
            None,
        )
        if message is None or not (
            isinstance(board, dict)
            and is_integer(board.get("version"), 1)
            and isinstance(board.get("rules"), str)
            and isinstance(board.get("protocol"), str)
        ):
            return "failed"
        self._require_delivery_transport()
        if not self._wake_allowed(session, notice):
            return "not_allowed"
        if self._leases.get(session.identity) is not lease:
            return "waiting"
        prompt = wake_prompt(notice, role, room_name, message, board)
        self._notices.set_harness_state(session.scope, notice["event_id"], "submitting")
        submitted = await driver(lease.address, lease.token, prompt)
        if submitted is None:
            return "unknown"
        return "submitted" if submitted else "failed"


def _notice(event):
    message = event.get("message")
    if (
        not isinstance(message, dict)
        or not is_uuid(message.get("room_id"))
        or not is_integer(message.get("message_id"), 1, 2**63 - 1)
        or not is_uuid(message.get("sender_member_id"))
    ):
        raise unavailable()
    return {
        "event_id": event["event_id"],
        "room_id": message["room_id"],
        "message_id": message["message_id"],
        "sender_member_id": message["sender_member_id"],
    }


def _dm_notice(event):
    message = event.get("message")
    if (
        not isinstance(message, dict)
        or not is_uuid(message.get("dm_id"))
        or not is_integer(message.get("message_id"), 1, 2**63 - 1)
        or not is_uuid(message.get("sender_member_id"))
    ):
        raise unavailable()
    return {
        "event_id": event["event_id"],
        "kind": "dm",
        "dm_id": message["dm_id"],
        "message_id": message["message_id"],
        "sender_member_id": message["sender_member_id"],
    }
