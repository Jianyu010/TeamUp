"""Read projections for the local console using existing member authorization."""

import asyncio
import logging
import re
import sqlite3
import sys
from collections import Counter, OrderedDict
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import partial
from hashlib import sha256
from importlib.metadata import PackageNotFoundError, version
from typing import Protocol

from . import _hidden_rooms
from ._protocol import is_integer, is_string, is_uuid
from ._room_sync import (
    RoomAccess,
    RoomHistoryScope,
    RoomInvalidation,
    RoomSync,
    RoomTaskProjection,
    room_sync_generation,
)
from ._upstream import Request, unavailable
from .ipc import ClientError

expected_actor: ContextVar[tuple[str, str, int | None, str | None] | None] = ContextVar(
    "console_expected_actor", default=None
)


def require_expected_actor(session_id, session):
    expected = expected_actor.get()
    if expected is not None and (
        session_id, session.member_id, session.revision, session.binding.member_token
    ) != expected:
        raise ClientError("member_identity_changed", "Local actor changed")

PAGE = 30
ROOM_PAGE_LIMIT = 100
# Operations the local Console can serve for an authorized native session. The
# renderer hides a control whose capability this Client does not advertise
# (client-console.md#direct-messages-read-only). The participant-scoped DM index
# is negotiated per session instead, because it needs a secure private path and
# a Server that confirms the index.
CONSOLE_CAPABILITIES = (
    "archive",
    "board",
    "focused_rooms",
    "retention",
    "retirement",
    "room_settings",
    "server_version",
    "tasks",
)
HISTORY_DIRECTORIES = 8
TASK_OBSERVATION_SECONDS = 2
TASK_OBSERVATION_PAGES = 2
DIRECTORY_OBSERVATION_SECONDS = 3
PRESENCE_OBSERVATION_SECONDS = 2
# The opt-in DM index discovery must never hold a Workspace inventory open.
DM_NEGOTIATION_SECONDS = 2
VERSION_OBSERVATION_SECONDS = 10 if sys.platform == "win32" else 2
# Task-read failures that legitimately exclude a reader from the room task union: it
# must acknowledge the Board first, or it is not (or no longer) a member of the room.
_TASK_UNION_EXCLUDED = frozenset(
    {"board_ack_required", "not_registered", "not_found", "forbidden", "membership_changed"}
)
TASK_COUNT_PAGE = 5000
TASK_COUNT_PAGES = 20
MAX_BEFORE = 1 << 63  # The Server treats this as an unbounded latest-page read.

# The reserved sender of TeamUp system lines; never a directory member.
TEAMUP_MEMBER_ID = "00000000-0000-4000-8000-000000000000"


@dataclass(frozen=True)
class _MessageMember:
    label: str
    route_name: str
    legacy_title: str | None = None


def _message_members(members: list[dict]) -> dict[str, _MessageMember]:
    profiles = {}
    for member in members:
        label = member["role_description"]
        name = label
        title = None
        structured_name = member.get("name")
        if isinstance(structured_name, str) and is_string(structured_name):
            name = structured_name
        else:
            parts = [part.strip() for part in re.split(r":(?=\s)|：", label, maxsplit=1)]
            if len(parts) == 2 and all(parts):
                name, title = parts
        profiles[member["member_id"]] = _MessageMember(label, name, title)
    labels = Counter(profile.label for profile in profiles.values())
    route_names = Counter(profile.route_name for profile in profiles.values())
    return {
        identifier: _MessageMember(
            f"{profile.label} ({identifier[:8]})"
            if labels[profile.label] > 1 else profile.label,
            f"{profile.route_name} ({identifier[:8]})"
            if route_names[profile.route_name] > 1 else profile.route_name,
            profile.legacy_title,
        )
        for identifier, profile in profiles.items()
    }


def _message(item: dict, members: dict[str, _MessageMember]) -> dict:
    def member_for(identifier: str) -> _MessageMember:
        short_id = identifier[:8]
        return members.get(identifier) or _MessageMember(short_id, short_id)

    sender = item["sender_member_id"]
    sender_profile = member_for(sender)
    system = item.get("system")
    if sender == TEAMUP_MEMBER_ID and not isinstance(system, dict):
        # Older Servers or read paths may omit the projection; the reserved sender
        # is still TeamUp.
        system = {"kind": "unknown"}
    if isinstance(system, dict):
        # TeamUp system lines come from the reserved TeamUp sender, never a member.
        sender_profile = _MessageMember("TeamUp", "TeamUp")
    elif item.get("sender_retired") is True:
        label = f"Retired member ({sender[:8]})"
        sender_profile = _MessageMember(label, label)
    first_target = item["mention_member_id"]
    targets = item.get("mention_member_ids", [first_target] if first_target else [])
    target_profiles = [member_for(target) for target in targets]
    mentioned = [profile.label for profile in target_profiles]
    result = {
        "id": str(item["message_id"]),
        "sender": sender_profile.label,
        "sender_member_id": sender,
        "text": item["text"],
        "created_at": item.get("created_at"),
        "mentioned": mentioned[0] if mentioned else None,
        "recipient_member_ids": targets,
    }
    if len(mentioned) > 1:
        result["mentioned_recipients"] = mentioned
    if isinstance(system, dict) and isinstance(system.get("kind"), str):
        result["system"] = {"kind": system["kind"]}
    visible_targets = target_profiles[:2]
    displayed_profiles = [sender_profile, *visible_targets]
    legacy_titles = [profile.legacy_title for profile in displayed_profiles if profile.legacy_title]
    if legacy_titles or any(profile.route_name != profile.label for profile in displayed_profiles):
        result["routing"] = {
            "sender": sender_profile.route_name,
            "recipients": [profile.route_name for profile in visible_targets],
            "legacy_titles": legacy_titles,
        }
    return result


def _unresolved_sender(messages: list[dict], members: dict[str, _MessageMember]) -> bool:
    return any(
        item.get("sender_retired") is not True
        and not isinstance(item.get("system"), dict)
        and item["sender_member_id"] != TEAMUP_MEMBER_ID
        and item["sender_member_id"] not in members
        for item in messages
    )


def _room_result(
    board: dict, history: dict, members: dict[str, _MessageMember], *,
    after: int | None, limit: int, has_older: bool | None = None,
) -> dict:
    messages = history["messages"]
    full = len(messages) == limit
    older = full if has_older is None else has_older
    result = {
        "state": "ready",
        "board": board,
        "older": str(messages[0]["message_id"]) if after is None and older else None,
        "more_recent": after is not None and full,
        "messages": [_message(item, members) for item in messages],
    }
    if "expired_through_message_id" in history:
        result["expired_through_message_id"] = str(history["expired_through_message_id"])
        result["history_truncated"] = history["history_truncated"]
    return result


def _profile_fields(member: dict) -> dict:
    return {
        field: value
        for field in ("name", "owner_username", "description")
        if is_string(value := member.get(field))
    }


def _linked_room_fields(room: dict) -> dict:
    fields = {field: room[field] for field in ("parent_room_id", "created_at", "expires_at") if field in room}
    if room.get("visible_to_enabled") is True:
        # A hidden room is always private, also where the answer does not say so.
        fields.update(visible_to_enabled=True, visibility="private")
    return fields


def _refusal(error: ClientError) -> dict:
    """A refused request, with the reason when the contract documents one."""
    return {"state": error.code, **({"reason": error.reason} if error.reason else {}),
            **({"disposition": error.disposition} if error.disposition else {})}


_REACHABILITY_STATES = ("ready", "disabled", "no_driver", "restricted", "held", "failing", "polling")


def _valid_reachability(value: object) -> bool:
    """A Server reachability report (member-liveness.md#reachability); null means none."""
    if not isinstance(value, dict) or set(value) != {"state", "rooms"}:
        return False
    rooms = value["rooms"]
    return value["state"] in _REACHABILITY_STATES and (
        rooms is None
        or isinstance(rooms, list) and len(rooms) <= 500 and all(is_uuid(room) for room in rooms)
    )


_LEADERSHIP_ROLES = ("leader", "deputy", "emergency_deputy")


def _leadership_projection(value) -> dict | None:
    """Keep a well-formed Server leadership projection (leadership.md); drop anything else."""
    if not isinstance(value, dict) or not is_integer(value.get("leadership_epoch"), 1):
        return None

    def holder(entry, *, source=False):
        if not isinstance(entry, dict) or not is_uuid(entry.get("member_id")):
            return None
        kept = {
            "member_id": entry["member_id"],
            "role_description": entry.get("role_description") if is_string(entry.get("role_description"), 200) else None,
            "description": entry.get("description") if is_string(entry.get("description"), 8000) else None,
            "available": entry.get("available") is True,
        }
        if source and entry.get("source") in ("appointed", "auto"):
            kept["source"] = entry["source"]
        return kept

    acting = value.get("acting_member_id")
    return {
        "leadership_epoch": value["leadership_epoch"],
        "leader": holder(value.get("leader")),
        "deputy": holder(value.get("deputy"), source=True),
        "emergency_deputy": holder(value.get("emergency_deputy")),
        "acting_member_id": acting if is_uuid(acting) else None,
    }


def installed_client_version() -> str | None:
    try:
        installed = version("teamup-client")
    except PackageNotFoundError:
        return None
    return None if installed == "0.0.0+unknown" else installed


def _member_with_presence(
    member: dict, presence: dict[str, dict] | None
) -> dict:
    identifier = member["member_id"]
    return {
        "id": identifier,
        "role": member["role_description"],
        **_profile_fields(member),
        "presence": (
            None
            if presence is None
            else presence.get(
                identifier, {"state": "unknown", "observed_at": None, "age_ms": None}
            )
        ),
    }


def _tasks_by_member(members: list[dict], tasks: list[dict]) -> dict[str, list[dict]]:
    roles = {member["member_id"]: member["role_description"] for member in members}
    by_member: dict[str, list[dict]] = {identifier: [] for identifier in roles}
    for task in tasks:
        participants = [
            {"id": identifier, "role": roles[identifier]}
            for identifier in task["participant_member_ids"]
            if identifier in roles
        ]
        for participant in participants:
            by_member[participant["id"]].append(
                {
                    "id": task["task_id"],
                    "title": task["title"],
                    "teammates": [peer for peer in participants if peer != participant],
                }
            )
    return by_member


@dataclass(frozen=True)
class ConsoleSession:
    id: str
    harness: str
    label: str
    token: str = field(repr=False)
    revision: int = 0
    member_id: str | None = None
    # How the chat joined, read when its row is described (joining.md).
    admission: Callable[[], dict] | None = field(default=None, compare=False, repr=False)


@dataclass(frozen=True)
class _JoinedRooms:
    """One session's memberships in the latest Workspace inventory that listed them."""

    session: ConsoleSession
    # When the listing was requested. A later request can be answered first.
    listed: int
    # Room -> its membership ID, if one was ever reported.
    rooms: dict[str, str | None]
    # Room -> when this Client last saw the member leave or rejoin it.
    changed: dict[str, int]


class SessionLifecycle(Protocol):
    async def verify_console_account(self, *, include_session_status: bool = False) -> str | None: ...

    def console_bindings_pending(self) -> bool: ...

    def console_inactive_read_errors(self) -> set[str]: ...

    def console_saved_binding_denied(self, members: dict[str, str | None]) -> bool: ...

    def console_read_interrupted(self, session_id: str, revision: int | None) -> bool: ...

    def console_workspace_revision(self) -> int: ...

    async def console_admin_session(self) -> dict: ...

    async def console_account_post(self, path: str, body: dict | None) -> dict: ...

    async def console_account_sessions(self) -> frozenset[str]: ...

    async def console_account_owner(self) -> str | None: ...

    def console_saw_hidden_rooms(self, session_id: str, room_ids: set[str]) -> None: ...

    def console_remembers_hidden_room(self, room_id: str) -> bool: ...

    async def console_create_hidden_room(self, session_id: str, params: dict) -> dict: ...

    async def console_change_visible_to(self, room_id: str, username: str, *, revoke: bool) -> dict: ...
    async def console_hide_room(self, room_id: str, policy_revision: int) -> dict: ...

    async def console_unhide_room(self, room_id: str, policy_revision: int) -> dict: ...

    async def console_maintenance_notice(self) -> dict: ...

    async def console_access(self, *, private: bool = False) -> dict: ...

    async def console_codex_owner_release(self, enabled: bool | None = None) -> dict: ...

    async def console_release_review(self, session_id: str) -> dict: ...

    async def console_release_chat(
        self, session_id: str, token: str, no_turn_running: bool, responsibility: bool
    ) -> dict: ...

    async def console_wake_settings(self, enabled: bool | None = None) -> dict: ...

    def console_retired_sessions(self) -> list[dict]: ...

    async def room_command(
        self, session_id: str, method: str, params: dict
    ) -> dict | None: ...

    def room_archived(self, session_id: str, room_id: str) -> None: ...

    async def console_session_action(
        self, session_id: str, room_id: str | None, membership_id: str | None
    ) -> dict: ...

    async def console_remove_session(self, session_id: str) -> dict: ...

    async def console_sessions_seen(self, session_ids: list[str]) -> dict: ...

    async def console_retired_history(
        self,
        session_id: str,
        *,
        after: int | None = None,
        kind: str | None = None,
        conversation: str | None = None,
        before: int | None = None,
    ) -> dict: ...


class ConsoleReader:
    def __init__(
        self,
        sessions: Callable[[], tuple[ConsoleSession, ...]],
        request: Request,
        lifecycle: SessionLifecycle | None = None,
        *,
        room_sync: RoomSync | None = None,
        launcher_warning: Callable[[], str | None] | None = None,
        wake_unconfirmed: Callable[[str], bool] | None = None,
        renew_account: Callable[[], Awaitable[None]] | None = None,
        version_scope: Callable[[], tuple[str | None, str | None]] | None = None,
        secure_private: Callable[[str], bool] | None = None,
    ):
        self._sessions = sessions
        self._request = request
        self._lifecycle = lifecycle
        self._room_sync = room_sync
        self._launcher_warning = launcher_warning
        self._wake_unconfirmed = wake_unconfirmed
        self._renew_account = renew_account
        self._version_scope = version_scope
        self._secure_private = secure_private
        self._cached_server_version: tuple[str | None, str | None, str] | None = None
        self._reads = asyncio.Semaphore(8)
        self._history_directories: OrderedDict[
            ConsoleSession, tuple[str, dict[str, _MessageMember]]
        ] = OrderedDict()
        self._version = installed_client_version()
        self._hidden_by_room: dict[str, bool] = {}  # every room that a list named
        self._room_memberships: dict[
            str, dict[str, tuple[int, int, str | None, str | None]]
        ] = {}
        self._workspace_observed = False
        # Orders room reads, room listings and the membership changes they show.
        self._membership_clock = 0
        self._joined_rooms: dict[str, _JoinedRooms] = {}
        self._task_paging_downgraded: set[tuple[str, str | None]] = set()
        self._task_paging_generations: dict[str, str | None] = {}
        # Negotiated DM index support per session, keyed by the binding identity
        # and the Server scope it was confirmed under.
        self._dm_capabilities: dict[tuple[str, int, str, tuple, int, int], bool] = {}
        # The same for hidden rooms (client-console.md#hidden-rooms-795).
        self._hidden_rooms_answer: tuple[tuple, dict] | None = None
        self._connection_epoch = 0
        self._transport_faults = 0

    def workspace_revision(self) -> int:
        return self._lifecycle.console_workspace_revision() if self._lifecycle else 0

    def workspace_has_denied_binding(self, workspace: dict) -> bool:
        denied = getattr(self._lifecycle, "console_saved_binding_denied", None)
        if denied is None:
            return False
        return denied({
            session["id"]: session.get("member_id")
            for session in workspace.get("sessions", [])
            if isinstance(session, dict) and session.get("state") == "ready"
            and isinstance(session.get("id"), str)
        })

    def room_preview_binding(self, identity: str) -> ConsoleSession | None:
        return self._current(identity)

    def room_preview_binding_interrupted(self, binding: ConsoleSession) -> bool:
        return self._read_interrupted(binding.id, binding.revision)

    def watch_room_preview_hints(self, callback: Callable[..., None]) -> Callable[[], None]:
        subscribe = getattr(self._lifecycle, "watch_console_room_hints", None)
        return subscribe(callback) if subscribe is not None else lambda: None

    def invalidate_room_preview(self, identity: str, room_id: str) -> None:
        if self._room_sync is not None:
            self._room_sync.invalidate_reader(identity, room_id)

    def native_generation_sessions(self) -> tuple[ConsoleSession, ...]:
        return tuple(self._sessions())

    async def native_server_generation(self, session: ConsoleSession) -> str | None:
        async def read(path, query):
            return await self._read(session, path, query)

        generation = await room_sync_generation(read)
        self._record_server_generation("", generation)
        return generation

    async def room_preview_generation(self, identity: str, room_id: str) -> str | None:
        session = self._current(identity)
        if session is None:
            raise self._session_error(identity)

        async def read(path, query):
            return await self._read(session, path, query)

        if self._room_sync is None:
            generation = await room_sync_generation(read)
            self._record_server_generation("", generation)
            return generation
        async with self._room_sync.open(
            identity, session.token, room_id, partial(self._session_error, identity, session.revision),
        ) as access:
            generation = await self._room_sync.observe_generation(access, read)
            self._record_server_generation(access.binding.server_profile, generation)
            return generation

    async def room_preview_presence(self, identity: str) -> tuple[str | None, dict]:
        session = self._current(identity)
        if session is None:
            raise self._session_error(identity)
        return await self._presence(session, strict=True)

    async def verify_console_account(self, *, include_session_status: bool = False) -> str | None:
        if self._lifecycle is None:
            return None
        owner = await self._lifecycle.verify_console_account(
            include_session_status=include_session_status,
        )
        if owner is not None and include_session_status and self._renew_account is not None:
            await self._renew_account()
        return owner

    async def maintenance_notice(self) -> dict:
        if self._lifecycle is None:
            return {"state": "unsupported"}
        return await self._lifecycle.console_maintenance_notice()

    async def access(self, *, private: bool = False) -> dict:
        if self._lifecycle is None:
            return {}
        return await self._lifecycle.console_access(private=private)

    async def change_password(self, credentials: dict) -> dict:
        if self._lifecycle is None:
            return {"state": "sign_in_required"}
        try:
            result = await self._lifecycle.console_account_post("/auth/password", credentials)
        except ClientError as error:
            if error.code == "unauthorized":
                return {"state": "wrong_credentials"}
            if error.code in {"session_expired", "session_revoked"}:
                return {"state": "sign_in_required"}
            if error.code in {"invalid_request", "rate_limited", "not_found"}:
                return {"state": error.code}
            return {"state": "unavailable"}
        return result if result == {"state": "ready"} else {"state": "unavailable"}

    async def admin_session(self) -> dict:
        if self._lifecycle is None:
            return {"state": "unavailable"}
        return await self._lifecycle.console_admin_session()

    async def codex_owner_release(self, enabled: bool | None = None) -> dict:
        if self._lifecycle is None:
            return {"state": "unavailable"}
        return await self._lifecycle.console_codex_owner_release(enabled)

    async def codex_release(
        self, identity: str, expected_member: str, confirmation: dict | None = None
    ) -> dict:
        if self._lifecycle is None:
            return {"state": "unavailable"}
        session = self._current(identity)
        if session is None or session.member_id != expected_member:
            return {"state": "member_identity_changed"}
        guard = expected_actor.set((identity, expected_member, session.revision, session.token))
        try:
            if confirmation is None:
                result = await self._lifecycle.console_release_review(identity)
            else:
                result = await self._lifecycle.console_release_chat(identity, **confirmation)
            self._current(identity)
            return result
        except ClientError as exc:
            if exc.code in ("forbidden", "member_identity_changed", "unauthorized"):
                return {"state": exc.code}
            raise
        finally:
            expected_actor.reset(guard)

    async def wake_settings(self, enabled: bool | None = None) -> dict:
        if self._lifecycle is None:
            return {"state": "unavailable"}
        return await self._lifecycle.console_wake_settings(enabled)

    def _current_version_scope(self) -> tuple[str | None, str | None]:
        if self._version_scope is not None:
            return self._version_scope()
        return None, None

    def _cached_version_for(self, scope: tuple[str | None, str | None]) -> str | None:
        cached = self._cached_server_version
        if cached is not None and cached[:2] == scope:
            return cached[2]
        self._cached_server_version = None
        return None

    async def versions(self) -> dict:
        requested_scope = self._current_version_scope()
        result: dict | None = None
        try:
            async with asyncio.timeout(VERSION_OBSERVATION_SECONDS):
                result = await self._request("GET", "/version", None)
        except ClientError as exc:
            # Only a 404 is an authoritative answer; any other failure is transient.
            authoritative = exc.code == "not_found"
        except TimeoutError:
            authoritative = False
        else:
            authoritative = True
        # Evaluate the scope when the answer arrives: an answer sent under another
        # (server_profile, server_generation) cannot describe the current Server.
        scope = self._current_version_scope()
        server_version: str | None
        if not authoritative or scope != requested_scope:
            server_version = self._cached_version_for(scope)
            state = "cached" if server_version is not None else "unavailable"
        else:
            reported = None if result is None else result.get("version")
            server_version = reported if is_string(reported, 100) else None
            if server_version is not None:
                self._cached_server_version = (scope[0], scope[1], server_version)
                state = "ready"
            else:
                self._cached_server_version = None
                state = "unknown"
        return {
            "client_version": self._version,
            "server_version": server_version,
            "server_state": state,
        }

    def _current(self, identity: str) -> ConsoleSession | None:
        session = next((item for item in self._sessions() if item.id == identity), None)
        expected = expected_actor.get()
        if expected is not None and identity == expected[0] and (
            session is None or (session.member_id, session.revision, session.token) != expected[1:]
        ):
            raise ClientError("member_identity_changed", "Local actor changed")
        return session

    def _read_interrupted(self, identity: str, revision: int | None) -> bool:
        interrupted = getattr(self._lifecycle, "console_read_interrupted", None)
        return interrupted is not None and interrupted(identity, revision)

    def _session_error(self, identity: str, revision: int | None = None) -> ClientError:
        if self._read_interrupted(identity, revision):
            return unavailable()
        return ClientError("not_found", "Local session is unavailable")

    def _membership_tick(self) -> int:
        self._membership_clock += 1
        return self._membership_clock

    def _record_memberships(self, listed: dict[str, int], reports: list, approved: set[str]) -> None:
        current = {session.id for session in self._sessions()}
        for identity in self._joined_rooms.keys() - current:
            del self._joined_rooms[identity]
        for session, description, listing in reports:
            # A failed listing says nothing about the session's memberships.
            if session.id not in approved or description["state"] != "ready":
                continue
            previous = self._joined_rooms.get(session.id)
            if previous is not None and previous.session != session:
                previous = None
            if previous is not None and previous.listed > listed[session.id]:
                continue
            rooms = {room["room_id"]: room.get("membership_id") for room in listing}
            changed = {}
            if previous is not None:
                # Stamp the change now, not when the listing was requested: a read issued
                # in between may predate it. At worst one current answer is dropped.
                now, changed = self._membership_tick(), dict(previous.changed)
                for room_id, known in previous.rooms.items():
                    if room_id not in rooms or None not in (known, rooms[room_id]) and known != rooms[room_id]:
                        changed[room_id] = now
                    elif rooms[room_id] is None:
                        rooms[room_id] = known
            self._joined_rooms[session.id] = _JoinedRooms(session, listed[session.id], rooms, changed)

    def _membership_fence(self, session: ConsoleSession, room_id: str) -> Callable[[], None]:
        """Capture the moment before a room read is issued for a member.

        Call the result once the answer is complete. It raises what a fresh read
        would report if a Workspace inventory has since shown that the member left
        or rejoined (client-console.md, late-response fencing). It runs outside the
        room sync, where this error would also drop commands of the new membership.
        """

        def observed() -> _JoinedRooms | None:
            joined = self._joined_rooms.get(session.id)
            return joined if joined is not None and joined.session == session else None

        issued, first = self._membership_tick(), observed() is None

        def confirm() -> None:
            joined = observed()
            if joined is None:
                return
            if joined.changed.get(room_id, 0) > issued:
                if room_id in joined.rooms:
                    raise ClientError("membership_changed", "Room membership changed")
                raise ClientError("not_found", "The member left the room")
            # Without an earlier inventory, only a listing requested after the read can
            # tell a departure from a room it had not listed yet. A room that no
            # inventory listed is unchanged: a closed room is read without a listing.
            if first and room_id not in joined.rooms and joined.listed > issued:
                raise ClientError("not_found", "The member left the room")

        return confirm

    async def _read(
        self, session: ConsoleSession, path: str, query: dict | None = None,
        *, guard: Callable[[], None] | None = None,
    ):
        if self.private_operations_disabled() and (
            path == "/rooms/private-retention-policy" or path.endswith("/invitations")
        ):
            raise ClientError("private_transport_unavailable", "Private operations are disabled.")
        async with self._reads:
            if self._current(session.id) != session:
                raise self._session_error(session.id, session.revision)
            if guard is not None:
                # The read may have waited on the read limit: confirm again
                # immediately before forwarding, never after.
                guard()
            try:
                response = await self._request("GET", path, session.token, query=query)
            except OSError:
                # A transport fault means the connection may have changed: a
                # negotiated capability is confirmed again before it is
                # advertised, even when the binding and Server scope are not.
                self._transport_faults += 1
                raise unavailable() from None
            if self._current(session.id) != session:
                raise self._session_error(session.id, session.revision)
            return response

    def private_operations_disabled(self, *, explicit: bool = False) -> bool:
        """Whether this profile refuses private operations itself.

        A refused request is answered `private_transport_unavailable` before any
        session lookup and without a request for it to the Server, so the Console
        can answer it while the Server can't be reached. Shares pass
        `explicit=True`: they also need the profile flag to be present and true,
        so a missing flag refuses them.
        """
        return getattr(self._lifecycle, "secure_private", not explicit) is not True

    async def _write(
        self, identity: str, path: str, body: dict | None,
        *, command: tuple[str, dict] | None = None,
        guard: Callable[[], None] | None = None,
    ) -> dict:
        if self.private_operations_disabled() and (
            "invitations" in path.split("/") or (body or {}).get("visibility") == "private"
            or {"invitation_token", "invitation_id"} & (body or {}).keys()
            or (
                command is not None
                and command[0] in {"invite_to_room", "revoke_room_invitation"}
            )
        ):
            raise ClientError("private_transport_unavailable", "Private operations are disabled.")
        async with self._reads:
            session = self._current(identity)
            if session is None:
                raise ClientError("not_found", "Local session is unavailable")
            if command is not None and self._lifecycle is not None:
                method, target = command
                response = await self._lifecycle.room_command(
                    identity, method, {**(body or {}), **target}
                )
                if response is not None:
                    return response
                if not path:
                    raise ClientError(
                        "unsupported_capability",
                        f"The Server does not advertise the durable {method} command; upgrade the Server.",
                    )
                session = self._current(identity)
                if session is None:
                    raise ClientError("not_found", "Local session is unavailable")
            if guard is not None:
                guard()
            result = await self._request("POST", path, session.token, body=body)
            if self._current(identity) != session:
                raise ClientError("not_found", "Local session is unavailable")
            return result

    def note_connection_change(self) -> None:
        """Forget negotiated capabilities after a reconnect (a connection-phase change)."""
        self._connection_epoch += 1
        self._dm_capabilities.clear()

    def _session_secure_private(self, session: ConsoleSession) -> bool:
        """Whether an explicit resolver confirms this session's secure private path.

        The Coordinator answers `binding_status.secure_private` from the same
        native private path for the sessions it serves (_coordinator.py), and a
        group-only provider never reaches this reader: it answers the Console
        through its own projection and denies the private read before any group
        I/O. A missing resolver, a non-True answer and a failing resolver all
        deny (client-console.md#direct-messages-read-only).
        """
        resolver = self._secure_private
        if resolver is None:
            resolver = getattr(self._lifecycle, "console_secure_private", None)
        if resolver is None:
            return False
        try:
            return resolver(session.id) is True
        except Exception:
            # An indeterminate answer denies the private read and the capability.
            logging.getLogger(__name__).warning(
                "The secure private path could not be confirmed for a session",
                exc_info=True,
            )
            return False

    def _dm_capability_key(self, session: ConsoleSession) -> tuple:
        return (
            session.id,
            session.revision,
            sha256(session.token.encode()).hexdigest(),
            self._current_version_scope(),
            self._connection_epoch,
            self._transport_faults,
        )

    def _private_queue_guard(self, session: ConsoleSession, expected_member: str | None):
        """Re-confirm a private request after it waited on the Client's read limit.

        The read may have queued behind other reads, so the current session
        object, the expected member and the explicit secure private path are
        confirmed again immediately before the request is forwarded. A failed
        re-check makes no upstream call.
        """

        def guard() -> None:
            current = self._current(session.id)
            if current is None or current != session:
                raise self._session_error(session.id, session.revision)
            if current.member_id != expected_member:
                raise ClientError("member_identity_changed", "Local actor changed")
            if not self._session_secure_private(current):
                raise ClientError(
                    "private_transport_unavailable",
                    "This session has no confirmed secure private path",
                )

        return guard

    async def _dm_index_supported(self, session: ConsoleSession) -> bool:
        """Confirm the participant-scoped DM index for one session.

        Support needs an explicit secure private path and a Server that confirms
        `dm_index: true` for the selected member through the opt-in discovery on
        `GET /v1/members/me` (client-server-v1.md#participant-scoped-dm-index-34).
        Only an answer from a successful discovery call is remembered: any
        failure, including a forbidden one, advertises nothing and is retried on
        the next refresh.
        """
        if not self._session_secure_private(session):
            return False
        key = self._dm_capability_key(session)
        cached = self._dm_capabilities.get(key)
        if cached is not None:
            return cached
        try:
            async with asyncio.timeout(DM_NEGOTIATION_SECONDS):
                profile = await self._read(
                    session, "/members/me", {"include_dm_index": "true"},
                    guard=self._private_queue_guard(session, session.member_id),
                )
        except (ClientError, TimeoutError):
            # A failed discovery is not an answer: nothing is advertised and the
            # next refresh asks again.
            return False
        supported = (
            isinstance(profile, dict)
            and profile.get("member_id") == session.member_id
            and profile.get("dm_index") is True
        )
        self._dm_capabilities[key] = supported
        return supported

    async def _hidden_rooms_offered(self, references: list[ConsoleSession]) -> dict:
        """What this Server offers for hidden rooms, as session fields: one answer serves every session.

        Like the DM index, only a real answer is remembered, for this connection alone.
        """
        session = next(filter(self._session_secure_private, references), None)
        if session is None:
            return {}
        key = (self._current_version_scope(), self._connection_epoch, self._transport_faults)
        if self._hidden_rooms_answer is None or self._hidden_rooms_answer[0] != key:
            try:
                async with asyncio.timeout(DM_NEGOTIATION_SECONDS):
                    answer = await self._read(
                        session, "/sync/capabilities",
                        guard=self._private_queue_guard(session, session.member_id),
                    )
            except (ClientError, TimeoutError) as exc:
                if not isinstance(exc, ClientError) or exc.code != "not_found":
                    return {}
                answer = None  # A Server without the route is an older one.
            self._hidden_rooms_answer = (key, {
                **({"hidden_rooms": True} if _hidden_rooms.offered(answer) else {}),
                **({"room_hiding": True} if _hidden_rooms.hiding_offered(answer) else {}),
                **({"room_unhiding": True} if _hidden_rooms.unhiding_offered(answer) else {}),
            })
        return self._hidden_rooms_answer[1]

    async def _dm_index_flags(
        self, references: list[ConsoleSession]
    ) -> dict[str, bool]:
        """Negotiate the DM index for the approved sessions of one inventory."""
        current = {session.id for session in self._sessions()}
        for key in tuple(self._dm_capabilities):
            if key[0] not in current:
                del self._dm_capabilities[key]
        if not references:
            return {}
        supported = await asyncio.gather(
            *(self._dm_index_supported(reference) for reference in references)
        )
        return {
            reference.id: flag
            for reference, flag in zip(references, supported, strict=True)
        }

    async def _describe(
        self, session: ConsoleSession, listed: dict[str, int],
    ) -> tuple[ConsoleSession, dict, list]:
        def requested() -> None:
            listed[session.id] = self._membership_tick()

        description = {
            "id": session.id,
            "label": session.label,
            "harness": session.harness,
            "state": "ready",
            "member_id": None,
            **(session.admission() if session.admission is not None else {}),
        }
        try:
            member = await self._read(session, "/members/me")
            description.update(_profile_fields(member))
            description["label"] = description.get("name", member["role_description"])
            description["member_id"] = member["member_id"]
            listing = await self._read(session, "/rooms", {"include_membership": "true"}, guard=requested)
        except ClientError as exc:
            description["state"] = exc.code
            return session, description, []
        self._remembered(session, listing["rooms"])
        return session, description, listing["rooms"]

    async def _directory_pages(self, session: ConsoleSession) -> list[dict]:
        rooms: list[dict] = []
        after: str | None = None
        while True:
            query: dict = {"limit": 100}
            if after is not None:
                query["after"] = after
            page = await self._read(session, "/room-directory", query)
            entries = page.get("rooms")
            if not isinstance(entries, list) or any(
                not isinstance(room, dict)
                or not is_uuid(room.get("room_id"))
                or not is_string(room.get("name"), 200)
                or room.get("history_policy") not in ("retained", "since_joining")
                or room.get("visibility", "public") not in ("public", "private")
                for room in entries
            ):
                raise unavailable()
            rooms.extend(entries)
            cursor = page.get("next_after")
            if cursor is None:
                return rooms
            if (
                not entries
                or cursor != entries[-1]["room_id"]
                or (after is not None and cursor <= after)
            ):
                raise unavailable()
            after = cursor

    async def _account_sessions(self) -> frozenset[str]:
        if self._lifecycle is None:
            return frozenset()
        try:
            return await self._lifecycle.console_account_sessions()
        except (ClientError, OSError):
            return frozenset()  # Unknown: no hidden room is shown from the directory.

    def _name(self, rooms: list[dict]) -> set[str]:
        """Note which rooms a list named, and answer which of them are hidden."""
        hidden = _hidden_rooms.hidden_ids(rooms)
        self._hidden_by_room.update({room["room_id"].lower(): room["room_id"].lower() in hidden for room in rooms})
        return hidden

    def _remembered(self, session: ConsoleSession, rooms: list[dict]) -> bool:
        """Whether the Client will look after every hidden room of this answer.

        A listed room can be saved for offline use without anyone joining it, so it is
        remembered before it is shown (room-visibility.md#callers).
        """
        if hidden := self._name(rooms):
            if self._lifecycle is None:
                return False
            try:
                self._lifecycle.console_saw_hidden_rooms(session.id, hidden)
            except (ClientError, OSError, sqlite3.Error):
                return False
        return True

    def for_offline_use(self, room_id: str | None, view: dict) -> dict | None:
        """What of this answer may be saved: of a hidden room only what a check will erase.

        It is asked when the view is saved, so an answer that was on its way while the
        Client forgot the room does not bring the room back. Called only for OFFLINE_VIEWS:
        with a room for the room pages, without one for the Workspace, which always has
        `rooms`.
        """
        if room_id is not None:
            return view if self._erasable(room_id) else None
        return {**view, "rooms": [room for room in view["rooms"] if self._erasable(room["id"])]}

    def _erasable(self, room_id: str) -> bool:
        hidden = self._hidden_by_room.get(room_id.lower())
        if not hidden:
            return hidden is False  # No list named the room yet, so it can be a hidden one.
        try:
            return self._lifecycle is not None and self._lifecycle.console_remembers_hidden_room(room_id)
        except (OSError, sqlite3.Error):
            return False

    async def _directory(
        self, candidates: list[ConsoleSession], deadline: float | None
    ) -> tuple[ConsoleSession | None, list[dict]]:
        now = asyncio.get_running_loop().time()
        stop = now + DIRECTORY_OBSERVATION_SECONDS
        if deadline is not None:
            stop = min(stop, deadline)
        if stop <= now:
            return None, []
        try:
            async with asyncio.timeout_at(stop):
                # One account's hidden rooms are never shown under another's
                # (room-visibility.md#callers).
                own = await self._account_sessions() if candidates else frozenset()
                for session in sorted(candidates, key=lambda item: item.id not in own):
                    try:
                        directory = await self._directory_pages(session)
                        self._name(directory)  # Whoever read it: an ordinary room may be saved.
                        shown = session.id in own and self._remembered(session, directory)
                        return session, [
                            room for room in directory if shown or room.get("visible_to_enabled") is not True
                        ]
                    except ClientError as exc:
                        # Another approved member can replace a lost credential.
                        if (
                            exc.code not in {"unauthorized", "not_registered"}
                            and self._current(session.id) == session
                        ):
                            break
        except TimeoutError:
            pass
        return None, []

    def _project_reports(
        self, reports: list, approved: set[str]
    ) -> tuple[list[dict], dict[str, dict]]:
        """Build the session list and room inventory from the approved reports."""
        sessions: list[dict] = []
        rooms: dict[str, dict] = {}
        for reference, session, joined in reports:
            if reference.id not in approved:
                continue
            sessions.append(session)
            for room in joined:
                identifier = room["room_id"]
                latest = room["latest_message_id"]
                shared = rooms.setdefault(
                    identifier,
                    {
                        "id": identifier,
                        "name": room["name"],
                        "latest_message_id": latest,
                        "memberships": [],
                        **_linked_room_fields(room),
                    },
                )
                if latest is not None and (shared["latest_message_id"] or 0) < latest:
                    shared["latest_message_id"] = latest
                epoch = room.get("leadership_epoch")
                if type(epoch) is int and epoch >= shared.get("leadership_epoch", 0):
                    shared["leadership_epoch"] = epoch
                    shared["leader_member_id"] = room.get("leader_member_id")
                projection = _leadership_projection(room.get("leadership"))
                if projection is not None and projection["leadership_epoch"] >= shared.get(
                    "leadership", {}
                ).get("leadership_epoch", 0):
                    shared["leadership"] = projection
                if room.get("can_remove_members") is True:
                    permissions = {"can_remove_members": True}
                else:
                    permissions = {}
                shared["memberships"].append(
                    {
                        "session": session["id"],
                        "acknowledged": room["acked_board_version"],
                        "current": room["current_board_version"],
                        "active_task": None,
                        **permissions,
                        **({"membership_id": room["membership_id"]} if room.get("membership_id") else {}),
                    }
                )
        return sessions, rooms

    async def workspace(
        self, *, directory_deadline: float | None = None, require_confirmed_bindings: bool = False,
    ) -> dict:
        listed: dict[str, int] = {}
        reports = await asyncio.gather(
            *(self._describe(item, listed) for item in self._sessions())
        )
        # The first projection only feeds the directory and task observation.
        draft = {
            reference.id
            for reference, _, _ in reports
            if self._current(reference.id) == reference
        }
        _, rooms = self._project_reports(reports, draft)
        directory_session, directory = await self._directory(
            [
                reference
                for reference, session, _ in reports
                if session["state"] == "ready"
            ],
            directory_deadline,
        )
        now = asyncio.get_running_loop().time()
        task_deadline = now + TASK_OBSERVATION_SECONDS
        if directory_deadline is not None:
            task_deadline = min(task_deadline, directory_deadline)
        active: dict[tuple[str, str], bool | None] = {}
        if now < task_deadline:
            by_session = {
                reference.id: (reference, session["member_id"])
                for reference, session, _ in reports
            }
            work = [
                (membership, room["id"])
                for room in rooms.values()
                for membership in room["memberships"]
                if membership["acknowledged"] == membership["current"]
            ]
            observations = await asyncio.gather(
                *(
                    self._participating(
                        *by_session[membership["session"]],
                        room_id,
                        deadline=task_deadline,
                    )
                    for membership, room_id in work
                )
            )
            active = {
                (membership["session"], room_id): value
                for (membership, room_id), value in zip(work, observations, strict=True)
            }
        if require_confirmed_bindings and self._bindings_pending():
            raise ClientError("unavailable", "Previously active bindings are still reconnecting")
        # Negotiation finishes before the final current-session filter, so a
        # session revoked while another session's discovery is in flight cannot
        # leave any of its metadata in the response.
        candidates = [
            reference
            for reference, session, _ in reports
            if session["state"] == "ready" and reference.member_id is not None
            and self._current(reference.id) == reference
        ]
        negotiated, hidden_rooms = await asyncio.gather(
            self._dm_index_flags(candidates), self._hidden_rooms_offered(candidates),
        )
        approved = {
            reference.id
            for reference, _, _ in reports
            if self._current(reference.id) == reference
        }
        sessions, rooms = self._project_reports(reports, approved)
        for room in rooms.values():
            for membership in room["memberships"]:
                membership["active_task"] = active.get((membership["session"], room["id"]))
        rooms = {
            identifier: room
            for identifier, room in rooms.items()
            if room["memberships"]
        }
        # Per-session negotiation: only a session that is still current at
        # projection time, whose explicit secure private path is still confirmed
        # and whose Server confirmed the index for that member advertises it.
        by_reference = {reference.id: reference for reference, _, _ in reports}
        for session in sessions:
            reference = by_reference.get(session["id"])
            if (
                reference is not None
                and self._current(reference.id) == reference
                and self._session_secure_private(reference)
            ):
                if negotiated.get(session["id"]) is True:
                    session["dm_index"] = True
                if session["state"] == "ready":
                    session.update(hidden_rooms)
        member_ids = {
            session["id"]: session.get("member_id")
            for session in sessions
            if session.get("state") == "ready"
        }
        self._room_memberships = {
            identifier: {
                item["session"]: (
                    item["current"],
                    item["acknowledged"],
                    item.get("membership_id"),
                    member_ids.get(item["session"]),
                )
                for item in room["memberships"]
            }
            for identifier, room in rooms.items()
        }
        self._record_memberships(listed, reports, approved)
        self._workspace_observed = True
        directory_available = (
            directory_session is not None and directory_session.id in approved
        )
        if directory_available:
            for entry in directory:
                identifier = entry["room_id"]
                room = rooms.setdefault(
                    identifier,
                    {
                        "id": identifier,
                        "name": entry["name"],
                        "latest_message_id": None,
                        "memberships": [],
                        **_linked_room_fields(entry),
                    },
                )
                room["history_policy"] = entry["history_policy"]
                room["visibility"] = entry.get("visibility", "public")
        ordered = sorted(
            rooms.values(),
            key=lambda entry: (
                not entry["memberships"],
                -int(entry["latest_message_id"] or 0),
                entry["name"].casefold(),
                entry["id"],
            ),
        )
        for room in ordered:
            message = room["latest_message_id"]
            room["latest_message_id"] = str(message) if message is not None else None
        result = {
            "sessions": sessions,
            "rooms": ordered,
            "directory_available": directory_available,
        }
        if self._lifecycle is not None:
            result["retired_sessions"] = self._lifecycle.console_retired_sessions()
        return result

    def workspace_with_wake_status(self, workspace: dict) -> dict:
        """Add current local delivery evidence to an authorized live response."""
        workspace = {**workspace, "capabilities": list(CONSOLE_CAPABILITIES)}
        if self._launcher_warning is not None and (warning := self._launcher_warning()):
            workspace["capability_notice"] = warning
        if self._wake_unconfirmed is None:
            return workspace
        diagnose = getattr(self._lifecycle, "console_wake_diagnosis", None)
        earlier = getattr(self._lifecycle, "console_earlier_chat_blocked", None)
        sessions = []
        for session in workspace["sessions"]:
            if session["state"] == "ready" and earlier and earlier(session["id"]):
                session = {**session, "earlier_chat_blocked": True}
            if session["state"] == "ready" and session["harness"] in ("codex", "dsh"):
                session = dict(session)
                if self._wake_unconfirmed(session["id"]):
                    session["wake_unconfirmed"] = True
                if diagnose and (diagnosis := diagnose(session["id"])):
                    session["wake_delivery"] = diagnosis
            sessions.append(session)
        return {**workspace, "sessions": sessions}

    async def live_workspace(self, *, directory_deadline: float | None = None) -> dict:
        pending = self._bindings_pending()
        workspace = await self.workspace(directory_deadline=directory_deadline)
        listed = {session["id"] for session in workspace["sessions"]}
        # A binding can be lost or come back during the read, and is then missing in this answer.
        if pending or self._bindings_pending() or any(session.id not in listed for session in self._sessions()):
            workspace["bindings_pending"] = True
        return {**self.workspace_with_wake_status(workspace), "expected_actor_supported": True}

    def _bindings_pending(self) -> bool:
        return self._lifecycle is not None and self._lifecycle.console_bindings_pending()

    async def session_action(
        self, session_id: str, room_id: str | None, membership_id: str | None
    ) -> dict:
        if self._lifecycle is None:
            return {"state": "not_found"}
        try:
            return await self._lifecycle.console_session_action(session_id, room_id, membership_id)
        except ClientError as exc:
            return {"state": exc.code}

    async def session_remove(self, session_id: str) -> dict:
        if self._lifecycle is None:
            return {"state": "not_found"}
        try:
            return await self._lifecycle.console_remove_session(session_id)
        except ClientError as exc:
            return {"state": exc.code}

    async def sessions_seen(self, session_ids: list[str]) -> dict:
        if self._lifecycle is None:
            return {"state": "ready"}
        try:
            return await self._lifecycle.console_sessions_seen(session_ids)
        except ClientError as exc:
            return {"state": exc.code}

    async def retired_history(
        self,
        session_id: str,
        *,
        after: int | None = None,
        kind: str | None = None,
        conversation: str | None = None,
        before: int | None = None,
    ) -> dict:
        if self._lifecycle is None:
            return {"state": "not_found"}
        async with self._reads:
            try:
                return await self._lifecycle.console_retired_history(
                    session_id, after=after, kind=kind, conversation=conversation, before=before
                )
            except ClientError as exc:
                return {"state": exc.code}

    async def _participating(
        self, session: ConsoleSession, member_id: str, room_id: str, *, deadline: float
    ) -> bool | None:
        after = 0
        try:
            async with asyncio.timeout_at(deadline):
                for _ in range(TASK_OBSERVATION_PAGES):
                    page = await self._read(
                        session,
                        f"/rooms/{room_id}/tasks",
                        {"status": "open", "after": after, "limit": 100},
                    )
                    if any(
                        member_id in task["participant_member_ids"]
                        for task in page["tasks"]
                    ):
                        return True
                    cursor = page["next_after"]
                    if cursor is None:
                        return False
                    if cursor <= after:
                        return None
                    after = cursor
                return None
        except (ClientError, TimeoutError):
            return None

    async def team(self, identity: str) -> dict:
        session = self._current(identity)
        if session is None:
            return {"state": "not_found", "members": []}
        as_of, presence = await self._presence(session, include_uptime=True)
        try:
            result = await self._read(session, "/members")
        except ClientError as exc:
            return {"state": exc.code, "members": []}
        observed_presence = presence if as_of is not None else None
        return {
            "state": "ready",
            "presence_as_of": as_of,
            "members": [
                _member_with_presence(member, observed_presence) for member in result["members"]
            ],
        }

    async def _presence(
        self, session: ConsoleSession, *, include_uptime: bool = False, strict: bool = False
    ) -> tuple[str | None, dict]:
        try:
            async with asyncio.timeout(PRESENCE_OBSERVATION_SECONDS):
                result = await self._read(session, "/presence")
        except (ClientError, TimeoutError):
            if strict:
                raise
            return None, {}
        presence = {}
        for member in result["members"]:
            state = member["state"]
            age = member.get("age_ms")
            observed_at = member.get("observed_at")
            if (
                state in ("online", "offline")
                and is_integer(age, 0)
                and is_string(observed_at)
            ):
                observation = {
                    "state": state,
                    "observed_at": observed_at,
                    "age_ms": age,
                }
                if state == "online" and _valid_reachability(reachability := member.get("reachability")):
                    observation["reachability"] = reachability
                if include_uptime and state == "online":
                    since = member.get("online_since")
                    duration = member.get("online_for_ms")
                    if is_string(since) and is_integer(duration, 0):
                        observation.update(online_since=since, online_for_ms=duration)
                presence[member["member_id"]] = observation
        return result["as_of"], presence

    async def _roster_tasks(
        self, session: ConsoleSession, room_path: str
    ) -> list[dict] | None:
        after = 0
        tasks = []
        try:
            async with asyncio.timeout(TASK_OBSERVATION_SECONDS):
                for _ in range(TASK_OBSERVATION_PAGES):
                    page = await self._read(
                        session,
                        f"{room_path}/tasks",
                        {"status": "open", "after": after, "limit": 100},
                    )
                    tasks.extend(page["tasks"])
                    cursor = page["next_after"]
                    if cursor is None:
                        return tasks
                    if cursor <= after:
                        break
                    after = cursor
        except (ClientError, TimeoutError):
            return None
        return None

    async def room_board(
        self, identity: str, room_id: str, draft: dict | None = None
    ) -> dict:
        path = f"/rooms/{room_id}/board"
        try:
            if draft is None:
                session = self._current(identity)
                if session is None:
                    return {"state": self._session_error(identity).code}
                confirm = self._membership_fence(session, room_id)
                board = await self._read(session, path + "/view")
                confirm()
            else:
                board = await self._write(
                    identity, path, draft, command=("publish_board", {"room_id": room_id})
                )
        except ClientError as exc:
            return _refusal(exc)
        return {"state": "ready", "board": board}

    async def focused_room_read(
        self, identity: str, room_id: str, operation: str, query: dict | None
    ) -> dict:
        session = self._current(identity)
        if session is None:
            return {"state": "not_found"}
        confirm = self._membership_fence(session, room_id)
        try:
            result = await self._read(session, f"/rooms/{room_id}/{operation}", query)
            if operation == "visible-to":
                result = await self._mark_own_account(result)
            confirm()
        except ClientError as exc:
            return {"state": exc.code}
        return {"state": "ready", **result}

    async def _mark_own_account(self, result: dict) -> dict:
        """Say which listed account this Console acts as (client-console.md#hidden-rooms-795)."""
        try:
            owner = await self._lifecycle.console_account_owner() if self._lifecycle is not None else None
        except (ClientError, OSError):
            owner = None
        accounts = [
            {**account, "own": True} if owner is not None and account.get("owner_id") == owner else account
            for account in result.get("accounts", ())
        ]
        return {**result, "accounts": accounts}

    async def focused_room_write(
        self, identity: str, room_id: str, operation: str, body: dict
    ) -> dict:
        commands = {
            "invite_to_room": ("invite_to_room", {"room_id": room_id}),
            "handoff_room_leadership": (
                "handoff_room_leadership", {"room_id": room_id}
            ),
        }
        command = commands.get(operation)
        path = "" if command is not None else f"/rooms/{room_id}/{operation}"
        try:
            result = await self._write(identity, path, body, command=command)
        except ClientError as exc:
            return _refusal(exc)
        return {"state": "ready", **result}

    async def revoke_room_invitation(
        self, identity: str, room_id: str, invitation_id: str
    ) -> dict:
        try:
            result = await self._write(
                identity,
                "",
                {},
                command=(
                    "revoke_room_invitation",
                    {"room_id": room_id, "invitation_id": invitation_id},
                ),
            )
        except ClientError as exc:
            return _refusal(exc)
        return {"state": "ready", **result}

    async def accept_room_invitation(
        self, identity: str, room_id: str, body: dict
    ) -> dict:
        try:
            result = await self._write(
                identity,
                "",
                body,
                command=("join_room", {"room_id": room_id}),
            )
        except ClientError as exc:
            return _refusal(exc)
        return {"state": "ready", **result}

    async def list_my_invitations(self, identity: str) -> dict:
        session = self._current(identity)
        if session is None:
            return {"state": "not_found"}
        try:
            result = await self._read(session, "/invitations", None)
        except ClientError as exc:
            return {"state": exc.code}
        return {"state": "ready", **result}

    def _private_scope(self, identity: str, expected_member: str):
        """Resolve the selected session for the member the view rendered for.

        Returns the session, or the answer that ends the read without any
        upstream call. The expected member is compared with the session's
        current member, and the read also requires the explicit secure private
        path, so a session that rebinds between render and read can never answer
        for a member other than the one on screen and no private read is
        dispatched without a confirmed private path.
        """
        try:
            session = self._current(identity)
        except ClientError as exc:
            return {"state": exc.code}
        if session is None:
            return {"state": "not_found"}
        if session.member_id != expected_member:
            return {"state": "member_identity_changed"}
        if not self._session_secure_private(session):
            return {"state": "private_transport_unavailable"}
        return session

    def _private_failure(self, identity: str, expected_member: str, error: ClientError) -> dict:
        """Classify a failed private request against the member the view rendered for."""
        try:
            current = self._current(identity)
        except ClientError as guard:
            return {"state": guard.code}
        if current is not None and current.member_id != expected_member:
            return {"state": "member_identity_changed"}
        return {"state": error.code}

    def _private_after_request(self, identity: str, expected_member: str) -> dict | None:
        """Re-check the expected member and the secure path after the upstream request."""
        try:
            current = self._current(identity)
        except ClientError as guard:
            return {"state": guard.code}
        if current is None or current.member_id != expected_member:
            return {"state": "member_identity_changed"}
        if not self._session_secure_private(current):
            # The private path was revoked while the read was in flight: the
            # answer is discarded and no data is returned.
            return {"state": "private_transport_unavailable"}
        return None

    async def room_shares(
        self, identity: str, expected_member: str, room_id: str, body: dict | None = None,
    ) -> dict:
        """Relay private share requests directly, without durable command storage."""
        if self.private_operations_disabled(explicit=True):
            return {"state": "private_transport_unavailable"}
        session = self._private_scope(identity, expected_member)
        if isinstance(session, dict):
            return session
        guard = self._private_queue_guard(session, expected_member)
        path = f"/rooms/{room_id}/share-tokens"
        try:
            if body is None:
                confirm = self._membership_fence(session, room_id)
                result = await self._read(session, path, guard=guard)
                confirm()
            else:
                if "share_id" in body:
                    path += f"/{body['share_id']}/revoke"
                    body = {}
                elif "share_token" in body:
                    path += "/redeem"
                result = await self._write(identity, path, body, guard=guard)
        except ClientError as exc:
            return self._private_failure(identity, expected_member, exc)
        denied = self._private_after_request(identity, expected_member)
        if denied is not None:
            return denied
        return {"state": "ready", **result}

    async def list_direct_messages(
        self, identity: str, expected_member: str, *,
        after: str | None = None, limit: int | None = None,
    ) -> dict:
        """List the selected session's own conversations (client-server-v1.md#participant-scoped-dm-index-34).

        The read is scoped to one locally approved session, requires the member
        the view rendered for, keeps no durable cache and passes no credential
        to the renderer.
        """
        session = self._private_scope(identity, expected_member)
        if isinstance(session, dict):
            return session
        query: dict = {}
        if after is not None:
            query["after"] = after
        if limit is not None:
            query["limit"] = limit
        try:
            result = await self._read(
                session, "/dms", query or None,
                guard=self._private_queue_guard(session, expected_member),
            )
        except ClientError as exc:
            return self._private_failure(identity, expected_member, exc)
        denied = self._private_after_request(identity, expected_member)
        if denied is not None:
            return denied
        return {"state": "ready", **result}

    async def direct_message_transcript(
        self, identity: str, dm_id: str, expected_member: str, *,
        after: int | None = None, limit: int | None = None,
    ) -> dict:
        """Relay the authorized transcript read of one conversation (direct-messages.md)."""
        session = self._private_scope(identity, expected_member)
        if isinstance(session, dict):
            return session
        query: dict = {}
        if after is not None:
            query["after"] = after
        if limit is not None:
            query["limit"] = limit
        try:
            result = await self._read(
                session, f"/dms/{dm_id}/messages", query or None,
                guard=self._private_queue_guard(session, expected_member),
            )
        except ClientError as exc:
            return self._private_failure(identity, expected_member, exc)
        denied = self._private_after_request(identity, expected_member)
        if denied is not None:
            return denied
        return {"state": "ready", **result}

    async def _private_account_post(self, path: str, body: dict | None) -> dict:
        """Send a human-account write that a private-disabled profile always refuses."""
        if self._lifecycle is None:
            return {"state": "unauthorized"}
        if self.private_operations_disabled():
            return {"state": "private_transport_unavailable"}
        try:
            result = await self._lifecycle.console_account_post(path, body)
        except ClientError as exc:
            return _refusal(exc)
        return {"state": "ready", **result}

    async def _hidden_room_write(self, write: Callable[[SessionLifecycle], Awaitable[dict]]) -> dict:
        """A write that needs a Server with hidden rooms (client-console.md#hidden-rooms-795)."""
        if self._lifecycle is None:
            return {"state": "unauthorized"}
        if self.private_operations_disabled():
            return {"state": "private_transport_unavailable"}
        try:
            async with self._reads:
                result = await write(self._lifecycle)
        except ClientError as exc:
            if exc.code == "unsupported_capability":
                return {"state": "unsupported"}
            return _refusal(exc)
        return {"state": "ready", **result}

    async def create_hidden_room(self, identity: str, body: dict) -> dict:
        return await self._hidden_room_write(
            lambda lifecycle: lifecycle.console_create_hidden_room(identity, body)
        )

    async def grant_room_visibility(self, room_id: str, username: str) -> dict:
        return await self._hidden_room_write(
            lambda lifecycle: lifecycle.console_change_visible_to(room_id, username, revoke=False)
        )

    async def revoke_room_visibility(self, room_id: str, username: str) -> dict:
        return await self._hidden_room_write(
            lambda lifecycle: lifecycle.console_change_visible_to(room_id, username, revoke=True)
        )

    async def hide_room(self, room_id: str, policy_revision: int) -> dict:
        return await self._hidden_room_write(
            lambda lifecycle: lifecycle.console_hide_room(room_id, policy_revision)
        )

    async def unhide_room(self, room_id: str, policy_revision: int) -> dict:
        return await self._hidden_room_write(
            lambda lifecycle: lifecycle.console_unhide_room(room_id, policy_revision)
        )

    async def confirm_trusted_pool(
        self, room_id: str, proposal_id: str, body: dict
    ) -> dict:
        return await self._private_account_post(f"/account/rooms/{room_id}/trusted-pool/proposals/{proposal_id}/confirm", body)

    async def reject_trusted_pool_proposal(self, room_id: str, proposal_id: str) -> dict:
        return await self._private_account_post(f"/account/rooms/{room_id}/trusted-pool/proposals/{proposal_id}/reject", None)

    async def update_trusted_pool(self, room_id: str, body: dict) -> dict:
        return await self._private_account_post(f"/account/rooms/{room_id}/trusted-pool", body)

    async def update_room_visibility(self, room_id: str, body: dict) -> dict:
        return await self._private_account_post(f"/account/rooms/{room_id}/visibility", body)

    async def recover_room_leadership(self, room_id: str, body: dict) -> dict:
        return await self._private_account_post(f"/account/rooms/{room_id}/recover-leadership", body)

    async def revive_private_room(self, room_id: str, body: dict) -> dict:
        return await self._private_account_post(f"/account/rooms/{room_id}/revive", body)

    async def private_retention_policy(self, identity: str) -> dict:
        session = self._current(identity)
        if session is None:
            return {"state": "not_found"}
        try:
            result = await self._read(session, "/rooms/private-retention-policy", None)
        except ClientError as exc:
            return {"state": exc.code}
        return {"state": "ready", **result}

    async def approve_private_retention(self, body: dict) -> dict:
        return await self._private_account_post("/account/private-retention-approvals", body)

    async def archive_room(self, identity: str, room_id: str) -> dict:
        try:
            result = await self._write(identity, f"/rooms/{room_id}/archive", None)
        except ClientError as exc:
            return {"state": exc.code}
        if self._lifecycle is not None:
            self._lifecycle.room_archived(identity, room_id)
        return {"state": "ready", **result}

    async def archived_rooms(self, identity: str, after: str | None = None) -> dict:
        session = self._current(identity)
        if session is None:
            return {"state": "not_found"}
        try:
            result = await self._read(session, "/rooms/archive", {"after": after} if after else None)
        except ClientError as exc:
            return {"state": exc.code}
        return {"state": "ready", **result}

    async def archived_room(
        self, identity: str, room_id: str, before: int = MAX_BEFORE
    ) -> dict:
        session = self._current(identity)
        if session is None:
            return {"state": "not_found"}
        path = f"/rooms/{room_id}"
        try:
            detail = await self._read(session, path)
            if not detail.get("archived_at"):
                return {"state": "not_found"}
            roster = (await self._read(session, f"{path}/members"))["members"]
            try:
                history = await self._read(session, f"{path}/messages", {"before": before, "limit": PAGE})
            except ClientError as exc:
                if exc.code != "board_ack_required":
                    raise
                history = None
        except ClientError as exc:
            return {"state": exc.code}
        messages = history["messages"] if history else []
        members = _message_members(roster)
        return {
            "state": "ready",
            "members": roster,
            **_linked_room_fields(detail),
            "history_state": "ready" if history else "board_ack_required",
            "history_truncated": bool(history and history.get("history_truncated")),
            "messages": [_message(item, members) for item in messages],
            "older": str(messages[0]["message_id"]) if len(messages) == PAGE else None,
        }

    async def remove_room_member(
        self, identity: str, room_id: str, member_id: str, membership_id: str
    ) -> dict:
        try:
            result = await self._write(
                identity, f"/rooms/{room_id}/members/{member_id}/remove",
                {"membership_id": membership_id},
                command=("remove_room_member", {"room_id": room_id, "member_id": member_id}),
            )
        except ClientError as exc:
            return _refusal(exc)
        return {"state": "ready", **result}

    async def room_members(
        self, identity: str, room_id: str, *, include_presence: bool = True,
    ) -> dict:
        session = self._current(identity)
        if session is None:
            return {"state": self._session_error(identity).code, "members": []}
        path = f"/rooms/{room_id}"
        confirm = self._membership_fence(session, room_id)
        try:
            detail = await self._read(session, path)
            if include_presence:
                (as_of, presence), tasks = await asyncio.gather(
                    self._presence(session), self._roster_tasks(session, path)
                )
            else:
                as_of, presence = None, {}
                tasks = await self._roster_tasks(session, path)
            # Read membership last so optional observations cannot outlive this read scope.
            members = (await self._read(
                session, f"{path}/members", {"include_membership": "true"}
            ))["members"]
            confirm()
        except ClientError as exc:
            return {"state": exc.code, "members": []}
        observed_presence = presence if as_of is not None else None
        by_member = _tasks_by_member(members, tasks) if tasks is not None else {}
        roster = []
        for member in members:
            item = {
                **_member_with_presence(member, observed_presence),
                "acknowledged": member["acked_board_version"],
                "tasks": by_member.get(member["member_id"]),
            }
            if membership_id := member.get("membership_id"):
                item["membership_id"] = membership_id
            if isinstance(liveness := member.get("liveness"), dict):
                item["liveness"] = liveness
            if member.get("leadership_role") in _LEADERSHIP_ROLES:
                item["leadership_role"] = member["leadership_role"]
            roster.append(item)
        return {
            "state": "ready",
            "current": detail["current_board_version"],
            "history_policy": detail["history_policy"],
            "presence_as_of": as_of,
            "members": roster,
        }

    def room_history_scope(
        self, identity: str, room_id: str, membership_id: str, board_version: int,
        *, member_id: str | None = None,
    ) -> RoomHistoryScope | None:
        if self._room_sync is None:
            return None
        return self._room_sync.history_scope(
            identity, room_id, membership_id, board_version, member_id=member_id,
        )

    def room_history_scope_current(self, stamp: RoomHistoryScope) -> bool:
        return self._room_sync is not None and self._room_sync.history_scope_current(stamp)

    def watch_room_preview_invalidations(
        self, watcher: RoomInvalidation
    ) -> Callable[[], None]:
        if self._room_sync is None:
            return lambda: None
        return self._room_sync.watch_invalidations(watcher)

    async def room(
        self,
        identity: str,
        room_id: str,
        before: int | None = None,
        *,
        after: int | None = None,
        limit: int | None = None,
        scope: RoomHistoryScope | None = None,
    ) -> dict:
        if limit is not None and not is_integer(limit, 1, ROOM_PAGE_LIMIT):
            return {"state": "invalid_request"}
        session = self._current(identity)
        if session is None:
            return {"state": self._session_error(identity).code}
        if scope is not None and (
            scope.binding.session_id != identity
            or scope.binding.token != session.token
            or scope.scope.room_id != room_id
        ):
            return {"state": "not_found"}
        if (
            self._room_sync is not None and before is not None
            and limit is not None and scope is not None
        ):
            page = self._room_sync.older_page(scope, before, limit)
            directory = self._history_directories.get(session)
            members = (
                directory[1]
                if directory is not None and directory[0] == scope.scope.server_generation
                else None
            )
            if page is not None and (
                not page.messages
                or (members is not None and not _unresolved_sender(page.messages, members))
            ):
                version = scope.board_version
                return _room_result(
                    {
                        "current": version, "acknowledged": version,
                        "membership_id": scope.scope.membership_id,
                    },
                    {"messages": page.messages},
                    members or {},
                    after=None,
                    limit=limit,
                    has_older=page.has_older,
                )
        context = (
            self._room_sync.open(
                identity, session.token, room_id, partial(self._session_error, identity, session.revision),
            )
            if self._room_sync is not None else nullcontext()
        )
        confirm = self._membership_fence(session, room_id)
        try:
            async with context as access:
                result = await self._room(
                    session, room_id, before, after, access,
                    limit=limit, scope=scope,
                )
            confirm()
            return result
        except ClientError as exc:
            return {"state": exc.code}

    async def _room(
        self, session: ConsoleSession, room_id: str, before: int | None, after: int | None,
        access: RoomAccess | None,
        *, limit: int | None, scope: RoomHistoryScope | None,
    ) -> dict:
        sync = self._room_sync if access is not None else None
        explicit_limit = limit is not None
        older_page = before is not None and explicit_limit
        page_size = PAGE if limit is None else limit
        if scope is not None and (access is None or access.binding != scope.binding):
            return {"state": self._session_error(session.id, scope.binding.revision).code}

        async def read(path: str, query: dict | None = None) -> dict:
            if access is not None:
                access.check()
            try:
                response = await self._read(session, path, query)
            except ClientError:
                if access is not None:
                    access.check()
                raise
            if access is not None:
                access.check()
            return response

        try:
            listing = await read("/rooms", {"include_membership": "true"})
            rooms = listing["rooms"]
            self._remembered(session, rooms)
        except ClientError as exc:
            if sync is not None and access is not None:
                sync.access_error(access, exc)
            return {"state": exc.code}
        selected = next((room for room in rooms if room["room_id"] == room_id), None)
        if selected is None:
            if sync is not None and access is not None:
                sync.room_missing(access)
            return {"state": "not_found"}

        board = {
            "current": selected["current_board_version"],
            "acknowledged": selected["acked_board_version"],
        }
        if after is None and before is None:
            if explicit_limit:
                # The directory can predate the messages in the committed projection.
                before = MAX_BEFORE
            else:
                latest = selected["latest_message_id"]
                if latest is None:
                    after = 0
                else:
                    before = min(latest + 1, MAX_BEFORE)
        query = (
            {"after": after, "limit": page_size}
            if after is not None
            else {"before": before, "limit": page_size}
        )
        if membership_id := selected.get("membership_id"):
            board["membership_id"] = membership_id
            query["membership_id"] = membership_id
        path = f"/rooms/{room_id}/messages"
        try:
            view = None
            generation = None
            if sync is not None and access is not None:
                if older_page:
                    generation = await sync.observe_generation(access, read)
                    if scope is not None:
                        if scope.scope.server_generation != generation:
                            raise unavailable()
                        if scope.scope.membership_id != membership_id:
                            raise ClientError("membership_changed", "Room membership changed")
                        if board["acknowledged"] != board["current"]:
                            raise ClientError("board_ack_required", "Room Board changed")
                        if board["current"] != scope.board_version:
                            sync.invalidate(access.binding, room_id)
                            raise unavailable()
                else:
                    view = await sync.refresh(access, selected, read)
            history = view.page(query) if view is not None else None
            legacy = history is None
            if history is None:
                history = await read(path, query)
            members: dict[str, _MessageMember] = {}
            directory_observed = False
            if history["messages"]:
                try:
                    directory = await read("/members")
                except ClientError as exc:
                    if self._current(session.id) != session or exc.code in {"not_found", "not_registered", "unauthorized"}:
                        raise
                else:
                    members = _message_members(directory["members"])
                    directory_observed = True
            if view is not None and not legacy and _unresolved_sender(history["messages"], members):
                # The active directory omits retired members. An authorized history read
                # distinguishes a retirement from a sender beyond the directory's limit.
                history = await read(path, query)
                legacy = True
            if sync is not None and access is not None:
                if view is None:
                    await sync.revalidate_legacy_binding(access)
                    if older_page and not sync.generation_current(
                        access.binding.server_profile, generation,
                    ):
                        raise unavailable()
                elif legacy:
                    await sync.revalidate_history(access, view, read)
                sync.check_view(access, view)
            if view is not None and explicit_limit and directory_observed:
                self._history_directories[session] = view.scope.server_generation, members
                self._history_directories.move_to_end(session)
                if len(self._history_directories) > HISTORY_DIRECTORIES:
                    self._history_directories.popitem(last=False)
        except ClientError as exc:
            if sync is not None and access is not None:
                sync.access_error(
                    access, exc,
                    membership_id=scope.scope.membership_id if scope is not None else membership_id,
                )
            if exc.code in {"not_found", "not_registered", "unauthorized", "member_identity_changed"}:
                return {"state": exc.code}
            return {"state": exc.code, "board": board, "messages": [], "older": None}

        return _room_result(
            board, history, members, after=after, limit=page_size,
            has_older=history.get("has_older") if explicit_limit and not legacy else None,
        )

    def _task_read_errors(
        self, failures: dict[str, str], prior_readers: frozenset[str] | None,
    ) -> set[str]:
        if prior_readers is None:
            errors = set(failures.values())
            if self._lifecycle is not None:
                errors.update(self._lifecycle.console_inactive_read_errors())
            return errors

        errors = {failures[identity] for identity in prior_readers & failures.keys()}
        for identity in prior_readers - failures.keys():
            # A reader can finish reconnecting while another member's request is in flight.
            if self._current(identity) is not None:
                errors.add("unavailable")
            else:
                errors.add(self._session_error(identity).code)
        return errors

    @staticmethod
    def _local_task_page(
        proj: RoomTaskProjection,
        status: str,
        order: str,
        after: int,
        before: int | None,
        page_size: int,
    ) -> tuple[list[dict], bool, int, int] | None:
        if proj.task_counts is None:
            return None
        has_more = proj.has_more_open if status == "open" else proj.has_more_finished
        floor = proj.window_floor_open if status == "open" else proj.window_floor_finished
        if order == "desc":
            if before is None:
                if has_more and len(proj.tasks) < page_size:
                    return None
                ordered = sorted(
                    proj.tasks, key=lambda task: task["task_number"], reverse=True
                )
            else:
                eligible = [
                    task for task in proj.tasks if task["task_number"] < before
                ]
                if has_more and (
                    floor is None or before <= floor or len(eligible) < page_size
                ):
                    return None
                ordered = sorted(
                    eligible, key=lambda task: task["task_number"], reverse=True
                )
            page_items = ordered[:page_size]
            session_more = len(ordered) > page_size or has_more
        else:
            if has_more and (floor is None or after < floor - 1):
                return None
            eligible = [task for task in proj.tasks if task["task_number"] > after]
            ordered = sorted(eligible, key=lambda task: task["task_number"])
            page_items = ordered[:page_size]
            session_more = len(ordered) > page_size
        return (
            page_items,
            session_more,
            proj.task_counts[status],
            proj.task_counts[f"{status}_unaddressed"],
        )

    def _record_server_generation(self, profile: str, generation: str | None) -> None:
        previous = self._task_paging_generations.get(profile)
        if profile not in self._task_paging_generations or previous != generation:
            for key in tuple(self._task_paging_downgraded):
                if key[0] == profile:
                    self._task_paging_downgraded.discard(key)
            self._task_paging_generations[profile] = generation

    def _task_paging_scope(self, session: ConsoleSession) -> tuple[str, str | None]:
        if self._room_sync is not None:
            scope_lookup = getattr(self._room_sync, "task_paging_scope_for_session", None)
            if scope_lookup is not None:
                scope = scope_lookup(session.id)
                if scope is not None:
                    self._record_server_generation(scope[0], scope[1])
                    return scope
        return ("", self._task_paging_generations.get(""))

    def _task_paging_enabled(self, session: ConsoleSession) -> bool:
        if self._room_sync is not None:
            supported = self._room_sync.task_paging_for_session(session.id)
            if supported is not None:
                return supported
        return self._task_paging_scope(session) not in self._task_paging_downgraded

    def _downgrade_task_paging(self, session: ConsoleSession) -> None:
        if self._room_sync is not None:
            self._room_sync.downgrade_task_paging_for_session(session.id)
            if self._room_sync.task_paging_for_session(session.id) is False:
                return
        self._task_paging_downgraded.add(self._task_paging_scope(session))

    @staticmethod
    def _aggregate_tasks(
        session_results: list[tuple[ConsoleSession, list[dict], bool, int | None, int | None]],
        *,
        effective_order: str,
        page_size: int,
        is_first_page: bool,
        freshness: str,
    ) -> dict:
        tasks: dict[str, dict] = {}
        scopes: dict[str, list[str]] = {}
        has_more = False
        totals: list[int] = []
        unaddressed_totals: list[int] = []
        all_have_totals = True
        all_have_unaddressed = True
        for session, items, session_more, total, unaddressed in session_results:
            has_more |= session_more
            if total is None:
                all_have_totals = False
            else:
                totals.append(total)
            if unaddressed is None:
                all_have_unaddressed = False
            else:
                unaddressed_totals.append(unaddressed)
            for task in items:
                identifier = task["task_id"]
                previous = tasks.get(identifier)
                if previous is None or task["version"] > previous["version"]:
                    tasks[identifier] = task
                scopes.setdefault(identifier, []).append(session.id)
        ordered = sorted(
            tasks.values(),
            key=lambda task: task["task_number"],
            reverse=effective_order == "desc",
        )
        page = ordered[:page_size]
        any_more = len(ordered) > page_size or has_more
        if effective_order == "desc":
            next_after = None
            next_before = str(page[-1]["task_number"]) if page and any_more else None
        else:
            next_after = str(page[-1]["task_number"]) if page and any_more else None
            next_before = None

        n_ready = len(session_results)
        if all_have_totals and totals:
            if n_ready == 1:
                total_count = totals[0]
                total_count_exact = True
            elif not any_more and is_first_page:
                total_count = len(tasks)
                total_count_exact = True
            elif all_have_unaddressed and all(
                t == u for t, u in zip(totals, unaddressed_totals, strict=True)
            ):
                total_count = max(totals)
                total_count_exact = True
            else:
                total_count = max(max(totals), len(tasks))
                total_count_exact = False
        else:
            total_count = len(tasks)
            total_count_exact = not any_more and is_first_page

        return {
            "state": "ready",
            "tasks": [
                {
                    **task,
                    "task_number": str(task["task_number"]),
                    "visible_to": scopes[task["task_id"]],
                }
                for task in page
            ],
            "next_after": next_after,
            "next_before": next_before,
            "total_count": total_count,
            "total_count_exact": total_count_exact,
            "freshness": freshness,
        }

    def _task_candidates(
        self, room_id: str, room_readers: frozenset[str] | None = None
    ) -> list[ConsoleSession]:
        all_sessions = self._sessions()
        if room_readers is not None:
            return [item for item in all_sessions if item.id in room_readers]
        if not self._workspace_observed:
            return list(all_sessions)
        members = self._room_memberships.get(room_id)
        if not members:
            return []
        acked = [
            item
            for item in all_sessions
            if item.id in members and members[item.id][0] == members[item.id][1]
        ]
        return acked if acked else [item for item in all_sessions if item.id in members]

    async def task_count(self, room_id: str, status: str) -> dict:
        """Exact count of distinct tasks visible to the room's local sessions.

        Every member sees every unaddressed task, so the union is the largest
        unaddressed count plus the distinct addressed task numbers each session
        can see (room-tasks contract, "Addressed task numbers").
        """
        candidates = self._task_candidates(room_id)
        path = f"/rooms/{room_id}/addressed-task-numbers"

        async def read_numbers(session):
            numbers: set[int] = set()
            unaddressed = None
            after = 0
            try:
                for _ in range(TASK_COUNT_PAGES):
                    query = {"status": status, "after": after, "limit": TASK_COUNT_PAGE}
                    result = await self._read(session, path, query)
                    if after == 0:
                        unaddressed = result.get("unaddressed_count")
                        if not is_integer(unaddressed, 0):
                            return session, None, "unavailable"
                    page = result.get("task_numbers")
                    if not isinstance(page, list) or not all(
                        is_integer(item, 1) for item in page
                    ):
                        return session, None, "unavailable"
                    numbers.update(page)
                    following = result.get("next_after")
                    if following is None:
                        return session, (unaddressed, numbers), None
                    if not is_integer(following, after + 1):
                        return session, None, "unavailable"
                    after = following
            except ClientError as exc:
                return session, None, exc.code
            return session, None, "too_many"

        fences = {item.id: self._membership_fence(item, room_id) for item in candidates}
        reports = await asyncio.gather(*(read_numbers(item) for item in candidates))
        unaddressed_counts: list[int] = []
        union: set[int] = set()
        failures: dict[str, str] = {}
        for session, value, code in reports:
            if self._current(session.id) != session:
                failures[session.id] = self._session_error(session.id, session.revision).code
                continue
            try:
                fences[session.id]()
            except ClientError as exc:
                failures[session.id] = exc.code
                continue
            if value is None:
                failures[session.id] = code
            else:
                unaddressed_counts.append(value[0])
                union |= value[1]
        if not unaddressed_counts:
            errors = self._task_read_errors(failures, None)
            state = next(
                (code for code in ("board_ack_required", "not_registered") if code in errors),
                "unavailable" if errors == {"unavailable"} else "not_found",
            )
            return {"state": state}
        # Only a stale Board is a by-design exclusion here. A not_found can also mean an
        # older Server without the route, whose private tasks would then be missed.
        exact = all(code == "board_ack_required" for code in failures.values())
        return {
            "state": "ready",
            "total_count": max(unaddressed_counts) + len(union),
            "total_count_exact": exact,
        }

    async def tasks(
        self,
        room_id: str,
        status: str,
        after: int = 0,
        *,
        order: str = "asc",
        before: int | None = None,
        limit: int | None = None,
        prior_readers: frozenset[str] | None = None,
        room_readers: frozenset[str] | None = None,
    ) -> dict:
        page_size = PAGE if limit is None else limit
        is_first_page = after == 0 and before is None
        candidates = self._task_candidates(room_id, room_readers)

        if self._room_sync is not None and candidates:
            local_results: list[
                tuple[ConsoleSession, list[dict], bool, int | None, int | None]
            ] = []
            room_meta = self._room_memberships.get(room_id, {})
            for session in candidates:
                meta = room_meta.get(session.id)
                if meta is None:
                    # Without the workspace's membership, Board and member identity the
                    # local projection cannot be checked against current authorization.
                    local_results = []
                    break
                proj = self._room_sync.read_tasks(
                    session.id,
                    room_id,
                    status=status,
                    membership_id=meta[2],
                    board_version=meta[0],
                    member_id=meta[3],
                )
                if proj is None:
                    local_results = []
                    break
                local_page = self._local_task_page(
                    proj, status, order, after, before, page_size
                )
                if local_page is None:
                    local_results = []
                    break
                items, session_more, total, unaddressed = local_page
                local_results.append((session, items, session_more, total, unaddressed))
            if local_results:
                return self._aggregate_tasks(
                    local_results,
                    effective_order=order,
                    page_size=page_size,
                    is_first_page=is_first_page,
                    freshness="cached",
                )

        path = f"/rooms/{room_id}/tasks"

        async def read_page(session):
            use_desc = order == "desc" and self._task_paging_enabled(session)
            if use_desc:
                query: dict[str, object] = {
                    "status": status,
                    "order": "desc",
                    "limit": page_size,
                }
                if before is not None:
                    query["before"] = before
                    query["include_counts"] = "false"
            else:
                effective_after = 0 if order == "desc" else after
                query = {
                    "status": status,
                    "after": effective_after,
                    "limit": page_size,
                }
                if effective_after > 0:
                    query["include_counts"] = "false"
            try:
                result = await self._read(session, path, query)
                return session, result, "desc" if use_desc else "asc"
            except ClientError as exc:
                if use_desc and before is None and exc.code == "invalid_request":
                    self._downgrade_task_paging(session)
                    try:
                        result = await self._read(
                            session,
                            path,
                            {"status": status, "after": 0, "limit": page_size},
                        )
                        return session, result, "asc"
                    except ClientError as retry_exc:
                        return session, {"state": retry_exc.code}, "asc"
                return session, {"state": exc.code}, "desc" if use_desc else "asc"

        fences = {item.id: self._membership_fence(item, room_id) for item in candidates}
        reports = await asyncio.gather(*(read_page(item) for item in candidates))
        session_results: list[
            tuple[ConsoleSession, list[dict], bool, int | None, int | None]
        ] = []
        failures = {}
        effective_orders: set[str] = set()
        for session, result, used_order in reports:
            if self._current(session.id) != session:
                failures[session.id] = self._session_error(session.id, session.revision).code
                continue
            try:
                fences[session.id]()
            except ClientError as exc:
                failures[session.id] = exc.code
                continue
            if "state" in result:
                failures[session.id] = result["state"]
                continue
            effective_orders.add(used_order)
            session_more = (
                result.get("next_before") is not None
                if used_order == "desc"
                else result.get("next_after") is not None
            )
            total = result.get("total_count")
            unaddressed = result.get("unaddressed_count")
            session_results.append(
                (
                    session,
                    result["tasks"],
                    session_more,
                    total if is_integer(total, 0) else None,
                    unaddressed if is_integer(unaddressed, 0) else None,
                )
            )
        if not session_results:
            errors = self._task_read_errors(failures, prior_readers)
            state = next(
                (code for code in ("board_ack_required", "not_registered") if code in errors),
                "unavailable" if errors == {"unavailable"} else "not_found",
            )
            return {"state": state, "tasks": [], "next_after": None, "next_before": None}
        effective_order = "desc" if effective_orders == {"desc"} else "asc"
        aggregated = self._aggregate_tasks(
            session_results,
            effective_order=effective_order,
            page_size=page_size,
            is_first_page=is_first_page,
            freshness="live",
        )
        # A reader that failed for any reason other than a by-design exclusion may hold
        # private tasks the union cannot see, so the union total is only a lower bound.
        if any(code not in _TASK_UNION_EXCLUDED for code in failures.values()):
            aggregated["total_count_exact"] = False
        return aggregated

    async def task_events(self, identity: str, room_id: str, task_id: str, after: int):
        session = self._current(identity)
        if session is None:
            return {"state": self._session_error(identity).code}
        confirm = self._membership_fence(session, room_id)
        try:
            result = await self._read(
                session,
                f"/rooms/{room_id}/tasks/{task_id}/events",
                {"after": after, "limit": PAGE},
            )
            confirm()
        except ClientError as exc:
            return {"state": exc.code}
        cursor = result["next_after"]
        return {
            "state": "ready",
            "events": result["events"],
            "next_after": str(cursor) if cursor is not None else None,
        }

    async def task_action(
        self, identity: str, room_id: str, task_id: str, action: str, body: dict | None
    ) -> dict:
        method = {"join": "join_task", "progress": "report_progress", "finish": "finish_task"}.get(action)
        command = (method, {"room_id": room_id, "task_id": task_id}) if method else None
        try:
            result = await self._write(
                identity, f"/rooms/{room_id}/tasks/{task_id}/{action}", body,
                command=command,
            )
        except ClientError as exc:
            return _refusal(exc)
        finally:
            # Even a rejected write (such as a conflict) shows the projection may be behind.
            if self._room_sync is not None:
                self._room_sync.note_task_write(room_id)
        return {"state": "ready", "task": result}
