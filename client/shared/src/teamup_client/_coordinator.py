"""Route local agent and owner requests and supervise verified member sessions."""

import asyncio
import logging
import secrets
import sqlite3
from collections.abc import Callable
from contextlib import asynccontextmanager, nullcontext, suppress
from dataclasses import replace
from functools import partial
from pathlib import Path
from random import uniform

from . import _hidden_rooms, _joining
from ._antigravity_tickets import Tickets
from ._binding_types import ConfirmedBinding
from ._console_data import ConsoleSession, expected_actor, require_expected_actor
from ._delivery import DEFAULT_PRESENCE_INTERVAL
from ._ipc_operations import (
    IDENTITY,
    MINT_TICKET,
    OPERATIONS,
    OWNER_OPERATIONS,
    REDEEM_TICKET,
    valid_params,
)
from ._local import LocalError
from ._protocol import is_integer, is_string
from ._worker_manager import WorkerManager
from .communication import ChangeWatcher, MessageSender, TextMessage
from .ipc import ClientError, invalid_authorization

PRESENCE_INTERVAL = DEFAULT_PRESENCE_INTERVAL
# Spacing between early heartbeats sent because the reachability report changed.
REACHABILITY_RENEWAL_SPACING = 1
MEMBER_REJECTION_RETRY_SECONDS = 5
MEMBER_REJECTION_MAX_RETRY_SECONDS = 60
# What a store or a saved file that cannot be used raises while a hidden room is forgotten.
_FORGET_FAILURES = (LocalError, OSError, KeyError, TypeError, ValueError, sqlite3.Error)
MEMBER_REJECTIONS = frozenset({"not_registered", "unauthorized", "member_identity_changed"})


class Coordinator:
    def __init__(
        self, bindings, delivery, inbox, lifecycle, upstream, notices, *,
        sender, watcher, inbox_reader, open_console=None, review_worker=None, worker_manager=None,
        profile_path=None, can_quit=False,
    ):
        self.bindings = bindings
        self._profile_path = profile_path
        self._can_quit = can_quit
        self._tickets = Tickets()
        self.secure_private = bindings.secure_private
        self.delivery = delivery
        self.delivery.capability_retry_interval = PRESENCE_INTERVAL
        self.inbox = inbox
        self.lifecycle = lifecycle
        self._sessions = bindings.sessions
        self._leases = bindings.leases
        self._notices = notices
        self._upstream = upstream
        self._sender = sender
        self._watcher = watcher
        self._inbox_reader = inbox_reader
        self._room_commands = None
        self._room_invalidator = None
        self._forget_saved_room: Callable[[str], None] | None = None
        self._console_room_hints = set()
        self._room_revision = 0
        self._open_console = open_console
        self._review_worker = review_worker
        self.worker_manager = WorkerManager() if worker_manager is None else worker_manager
        self._reachability_supported = True
        self._workers: set[asyncio.Task] = set()
        self._hidden_checks: dict[tuple[str, str], asyncio.Event] = {}  # one per open stream

    async def verify_account(self):
        return await self.bindings.verify_account()

    async def verify_console_account(self, *, include_session_status=False):
        return await self.bindings.verify_console_account(include_session_status=include_session_status)

    async def console_account_post(self, path: str, body: dict | None) -> dict:
        if not self.secure_private and (
            path.startswith(("/account/private-", "/account/rooms/"))
            or path.endswith("/revive")
            or (body or {}).get("visibility") == "private"
        ):
            raise ClientError("private_transport_unavailable", "Private operations are disabled.")
        token = self.bindings.account_token
        if not token:
            raise ClientError("unauthorized", "Sign in with a TeamUp account first.")
        return await self._upstream.request(
            "POST", path, token, body=body, member_auth=False
        )

    async def console_account_sessions(self) -> frozenset[str]:
        """The Console sessions whose members belong to the Console's own account."""
        owner = await self.console_account_owner()
        return frozenset(
            self._console_id(identity) for identity, session in self._sessions.items()
            if owner is not None and session.owner_id == owner
        )

    async def console_account_owner(self) -> str | None:
        return await self.bindings.console_account_owner()

    def console_saw_hidden_rooms(self, session_id: str, room_ids: set[str]) -> None:
        """The Console was told of these hidden rooms, so the check has to look after them too."""
        session = self.bindings.console_session(session_id)
        if session is None:
            raise ClientError("not_found", "Unknown or unapproved session")
        self._notices.remember_hidden_rooms(session.scope, room_ids)

    def console_remembers_hidden_room(self, room_id: str) -> bool:
        """Whether some check will forget this room, so that it may be saved for offline use."""
        return self._notices.remembers_hidden_room(room_id)

    async def console_create_hidden_room(self, session_id: str, params: dict) -> dict:
        """Create a hidden root room as one approved session's member (client-console.md)."""
        session = await self._console_actor(session_id)
        return await self._owner_room_request(session, "create_room", params)

    async def console_change_visible_to(self, room_id: str, username: str, *, revoke: bool) -> dict:
        """The signed-in human lets an account see a hidden room, or no longer."""
        path = f"/account/rooms/{room_id}/visible-to" + ("/revoke" if revoke else "")
        return await self._hidden_room_post(path, {"username": username}, _hidden_rooms.offered)

    async def console_hide_room(self, room_id: str, policy_revision: int) -> dict:
        """The signed-in human turns an existing room into a hidden one."""
        return await self._hidden_room_post(
            f"/account/rooms/{room_id}/visible-to/enable", {"policy_revision": policy_revision},
            _hidden_rooms.hiding_offered,
        )

    async def console_unhide_room(self, room_id: str, policy_revision: int) -> dict:
        """The signed-in human turns a hidden room into an ordinary private one."""
        return await self._hidden_room_post(
            f"/account/rooms/{room_id}/visible-to/disable", {"policy_revision": policy_revision},
            _hidden_rooms.unhiding_offered,
        )

    async def _hidden_room_post(self, path: str, body: dict, offers) -> dict:
        if self.secure_private and self.bindings.account_token:
            await _hidden_rooms.require_offered(partial(
                self._upstream.request, "GET", "/auth/capabilities",
                self.bindings.account_token, member_auth=False,
            ), offers)
        return await self.console_account_post(path, body)

    async def verify_console_bindings(self):
        """Populate the first workspace with bindings checked at sign-in."""
        if not self.bindings.signed_in_console:
            return
        await self.verify_account()
        reads = asyncio.Semaphore(8)

        async def verify(identity):
            async with reads:
                await self.confirmed_binding(self._console_id(identity))

        async def verify_archive(record):
            async with reads:
                with suppress(ClientError, OSError):
                    await self.lifecycle.authorize_legacy_archive(record["scope"], record["member_id"])

        archives = [
            record for record in self.bindings.retired.values() if record.get("owner_id") is None
        ]
        with suppress(TimeoutError):
            async with asyncio.timeout(3):
                await asyncio.gather(
                    *(verify(identity) for identity in tuple(self._sessions)),
                    *(verify_archive(record) for record in archives),
                )

    async def _verify_member(self, session, *, ask=False):
        return await self.bindings.verify_member(session, self.lifecycle.sync_retirement, ask=ask)

    def _binding(self, session):
        self.bindings.require_binding(session)
        return self.bindings.binding_snapshot(session)

    async def confirmed_binding(self, session_id: str) -> ConfirmedBinding | None:
        """Check the current member for an approved binding without enrolling it."""
        session = self.bindings.console_session(session_id)
        if session is None:
            return None
        try:
            await self._verify_member(session)
            return self._binding(session)
        except (ClientError, OSError, sqlite3.Error):
            return None

    def binding_current(self, binding: ConfirmedBinding) -> bool:
        """Check local authorization and revision before using a captured binding."""
        session = self.bindings.console_session(binding.session_id)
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

    def set_saved_room_eraser(self, forget):
        self._forget_saved_room = forget

    def watch_console_room_hints(self, callback):
        self._console_room_hints.add(callback)

        def unsubscribe():
            self._console_room_hints.discard(callback)

        return unsubscribe

    def _console_room_changed(self, session, room_id, *, invalidated=False):
        session_id = self._console_id(session.identity)
        for callback in tuple(self._console_room_hints):
            callback(session_id, room_id, invalidated)

    def invalidate_rooms(self, session, room_id=None):
        self._room_revision += 1
        if self._room_invalidator is not None and session.member_id is not None:
            self._room_invalidator(self.bindings.binding_snapshot(session), room_id)
        self._console_room_changed(session, room_id, invalidated=True)

    def invalidate_binding(self, session):
        if self._room_commands is not None and session.member_id is not None:
            binding = self.bindings.binding_snapshot(session)
            self._room_commands.invalidate_member(
                binding.server_profile, binding.account_id, binding.member_id
            )
        self.invalidate_rooms(session)

    def _require_transport(self, method, params):
        if self.secure_private:
            return
        if (
            method in {
                "open_dm", "send_dm", "read_dm", "invite_to_room", "list_room_invitations",
                "revoke_room_invitation", "list_my_invitations", "private_retention_policy",
                "revive_room",
            }
            or params.get("visibility") == "private" or "visible_to" in params
            or "invitation_id" in params or "invitation_token" in params
            or "room_id" in params or "parent_room_id" in params
            or method in {"list_rooms", "list_joinable_rooms", "list_archived_rooms",
                          "notifications", "mention_status"}
        ):
            raise ClientError("private_transport_unavailable", "Private operations are disabled.")

    async def room_command(self, session_id, method, params):
        self._require_transport(method, params)
        if self._room_commands is None or not self._room_commands.supports(method):
            return None
        session = await self._console_actor(session_id)
        result = await self._dispatch_room_command(session, method, params)
        if result is not None:
            self._remember_rooms(session, method, result)
        return result

    async def _console_actor(self, session_id):
        """The approved session a Console write names, with its member confirmed."""
        session = self.bindings.console_session(session_id)
        if session is None:
            raise ClientError("not_found", "Unknown or unapproved session")
        expected = expected_actor.get()
        if expected is not None and (session_id, session.member_id, session.revision, session.binding.member_token) != expected:
            raise ClientError("member_identity_changed", "Local actor changed")
        await self._verify_member(session)
        if expected is not None and (self.bindings.console_session(session_id) is not session or
                                     (session_id, session.member_id, session.revision, session.binding.member_token) != expected):
            raise ClientError("member_identity_changed", "Local actor changed")
        return session

    def room_archived(self, session_id, room_id):
        if self.bindings.console_session(session_id) is None:
            return
        for session in self._sessions.values():
            self._room_access_ended(session, room_id, archived=True)

    def _room_access_ended(self, session, room_id, *, membership_id=None, archived=False):
        self.invalidate_rooms(session, room_id)
        if (self._room_commands is not None and session.member_id is not None
                and (archived or membership_id is not None)):
            binding = self.bindings.binding_snapshot(session)
            self._room_commands.invalidate_room(
                binding.server_profile, binding.account_id, binding.member_id, room_id,
                membership_id=membership_id,
            )

    async def _dispatch_room_command(self, session, method, params, *, chat_kind=None, own_chat=False):
        binding = self._binding(session)
        if chat_kind is not None:
            binding = replace(binding, chat_kind=chat_kind, own_chat=own_chat)
        commands = self._room_commands
        assert commands is not None
        try:
            result = await commands.execute(binding, method, params)
        except ClientError as exc:
            if exc.code == "member_identity_changed" and self.binding_current(binding):
                self.bindings.suspend_binding(session, inconsistent=True)
            raise
        self.bindings.require_binding(session, binding.revision)
        return result

    # Leases -----------------------------------------------------------------

    def _set_lease(self, identity, lease):
        return self.bindings.set_lease(identity, lease)

    def attach(self, key, session_ref, params):
        return self.bindings.attach(key, session_ref, params)

    # Calls ------------------------------------------------------------------

    async def execute(self, key, method, params, session_ref=None):
        try:
            return await self._execute(key, method, params, session_ref)
        except ClientError as exc:
            answer = _joining.answer(method, exc)
            if answer is exc:
                raise
            raise answer from None

    async def _execute(self, key, method, params, session_ref):
        is_owner = self.bindings.owner_key is not None and secrets.compare_digest(
            key.encode(), self.bindings.owner_key.encode()
        )
        if method == "dsh_setup_hint":
            if is_owner or not self.bindings.knows_key(key) or self.bindings.ticket_installation(key):
                raise _joining.unknown_key()
            if params or session_ref is not None:
                raise ClientError("invalid_request", "The DSH setup hint takes no parameters or session.")
            return {"hint": _joining.dsh_setup_hint(self._profile_path, can_quit=self._can_quit)}
        if method == "adapter_features":
            # Answered by the Client alone: no Server, no approved session and nothing
            # about the session in it (member-origin.md#the-value-between-adapter-and-client).
            if not self.bindings.knows_key(key):
                raise _joining.unknown_key()
            return {"id_source": True}
        if method in {"message_controls", "messages", "message_status"}:
            try:
                return self._local_messages(key, method, params, session_ref, is_owner)
            except (sqlite3.Error, ValueError, TypeError, OSError):
                raise ClientError("unavailable", "Local status unavailable. Check message status again.") from None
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
        if method == "antigravity_redeem_ticket":
            installation = self.bindings.installation_id(key)
            if not installation or session_ref is not None or not valid_params(REDEEM_TICKET, params):
                raise invalid_authorization()
            return self._tickets.redeem(installation, **params)
        if method == "antigravity_mint_ticket":
            installation = self.bindings.ticket_installation(key)
            if not installation or session_ref is not None or not valid_params(MINT_TICKET, params):
                raise invalid_authorization()
            return self._tickets.mint(installation, **params)
        if is_owner:
            return await self._owner(method, params)
        if method == "publish_worker_offer":
            identity, _ = self.bindings.identity(key, session_ref)
            if self._review_worker is None:
                raise ClientError("unauthorized", "Worker sharing is disabled")
            await self._review_worker(identity, session_ref, method, params)
            params = {key: value for key, value in params.items() if key != "proof"}
        if method in ("worker_prompt", "worker_answer", "worker_share_prompt", "worker_share_answer"):
            identity, _ = self.bindings.identity(key, session_ref)
            if self._review_worker is None or session_ref is None:
                raise ClientError("unauthorized", "Interactive worker approval is unavailable")
            return await self._review_worker(identity, session_ref, method, params)
        folder = None
        if method == "register_session" and "folder" in params:
            # A hook reports a local folder. Never put it in the enrollment request.
            params = dict(params)
            folder = params.pop("folder")
            if not is_string(folder, 4096) or not Path(folder).is_absolute():
                raise ClientError("invalid_request", "Invalid registration folder")
        operation = OPERATIONS.get(method)
        if (
            operation is not None and "visible_to" in operation.optional
            and params.get("visible_to", ()) is None
        ):
            # Null is the same as leaving it out (room-visibility.md#create): an ordinary
            # room, which every Server offers.
            params = {name: value for name, value in params.items() if name != "visible_to"}
        if operation is None or not valid_params(operation, params):
            self.bindings.identity(key, session_ref)
            raise ClientError("invalid_request", "Invalid method or parameters")
        if method in ("register", "register_session") and params.keys() not in (
            {"name", "description"}, {"role_description"}
        ):
            self.bindings.identity(key, session_ref)
            raise ClientError(
                "invalid_request",
                "Provide a name of up to three words and a one-line description.",
            )
        identity, install = self.bindings.identity(key, session_ref)
        self._require_transport(method, params)
        if retired := self.bindings.retired.get(identity):
            if method == "retire_identity" and self.lifecycle.visible_retired(retired):
                return self.lifecycle.retirement_receipt(retired)
            raise self.bindings.retired_error()
        if pending := self.bindings.pending_retirements.get(identity):
            session, _ = pending
            if method == "retire_identity":
                return await self.lifecycle.retire(session)
            await self.lifecycle.sync_retirement(session)
            raise self.bindings.retired_error()
        session = await self.bindings.resolve(identity, install, session_ref, folder=folder)
        if method == "retire_identity":
            return await self.lifecycle.retire(session)

        await self._check_retirement(session)
        if method in {"register", "register_session"}:
            profile = await self.bindings.register(session, params, passive=method == "register_session")
            self.delivery.remember_members(session.scope, [profile])
            return profile
        if method == "binding_status":
            status = await self.bindings.binding_status(session, self.lifecycle.sync_retirement)
            # Stay in the same synchronous turn as the verified binding snapshot.
            delivery = (
                self.delivery.wake_delivery(
                    session.identity, status["wake_readiness"], release_enabled=self._release_enabled(session)
                )
                if status["state"] == "bound" else None
            )
            return {**status, "secure_private": self.secure_private, "wake_delivery": delivery}
        if method == "connect_binding":
            return await self.bindings.connect_binding(session, sync_retirement=self.lifecycle.sync_retirement, **params)
        if method == "release_binding":
            return await self.bindings.release_binding(session, self.lifecycle.sync_retirement)
        if method in {"release_wake", "connect_wake"}:
            return await self.bindings.set_wake_connected(session, method == "connect_wake", self.lifecycle.sync_retirement)

        durable = self._room_commands is not None and self._room_commands.supports(method)
        if session.member_id is not None or durable or self.bindings.signed_in_console:
            await self._verify_member(session)
        self.bindings.require_binding(session)
        revision = session.revision if session.member_id is not None else None

        binding = session.binding
        if method == "notifications":
            if event_ids := params.get("complete_event_ids"):
                await self.delivery.complete_mentions(session, event_ids)
            await self.delivery.sync_notifications(session)
            self.bindings.require_binding(session, revision)
            arrivals = await self.delivery.readable_arrivals(session)
            self.bindings.require_binding(session, revision)
            self.bindings.note_poll(session)
            codex_thread = (
                session_ref["id"] if session_ref is not None and session_ref["kind"] == "codex" else None
            )
            return self.delivery.read_notifications(
                session, params.get("after", 0), params.get("limit", 50), codex_thread=codex_thread,
                rooms=self.bindings.poll_rooms(session), arrivals=arrivals,
            )
        if method == "mention_status":
            arrivals = await self.delivery.readable_arrivals(session, unread_only=True)
            self.bindings.require_binding(session, revision)
            allowed_rooms = self.bindings.poll_rooms(session)
            if allowed_rooms is not None:
                arrivals = {pair for pair in arrivals if pair[0].lower() in allowed_rooms}
            return self.delivery.unread_status(session.scope, arrivals)
        if method == "turn_settled":
            self.delivery.note_session_activity(session, method, params)
            return {"accepted": True}
        own_chat = bool(session_ref and session_ref.get("kind") == "codex" and session_ref.get("id_source") == "call")
        try:
            if method == "send_message":
                chat_kind = None
                if session_ref and not self.bindings.managed_session(session.identity):
                    chat_kind = session_ref["kind"]
                submit = partial(
                    self._dispatch_room_command, session, method, chat_kind=chat_kind, own_chat=own_chat
                ) if durable else None
                async def direct(method, path, token, *, body):
                    self.bindings.require_binding(session, revision)
                    if durable:
                        actor = replace(self._binding(session), own_chat=own_chat)
                        return await self._room_commands.send_direct(actor, path, body)
                    return await self._bound_request(session, revision, method, path, token, body=body)

                sender: MessageSender[dict] = self._sender(
                    direct, binding.member_token,
                    submit, params.get("wake_event_id"),
                )
                target = params.get("mention_member_id")
                message = TextMessage(
                    params["room_id"], params["client_message_id"], params["text"],
                    (target,) if target else tuple(params.get("mention_member_ids", ())),
                )
                result = await sender.send_message(message)
            elif method == "send_dm" and self._room_commands is not None and session.member_id is not None:
                result = await self._room_commands.send_direct(
                    replace(self._binding(session), own_chat=own_chat),
                    operation.route.format(**params),
                    {k: v for k, v in params.items() if k != "dm_id"},
                )
            else:
                result = await self._dispatch_operation(
                    session, revision, binding, method, operation, params, durable
                )
        except ClientError as exc:
            if (method == "send_message" and session_ref and self._room_commands is not None
                    and exc.disposition is not None and exc.stored_operation):
                # Recheck the chat with the same credentials as a local status
                # read. A reconnect alone can invalidate the dispatch revision.
                # Never restore a hidden result or replace the original error.
                with suppress(Exception):
                    current = self.bindings.local_message_binding(key, session_ref)
                    exc.disposition = self._room_commands.message_status(
                        current, params["room_id"], params["client_message_id"],
                        operation_id=exc.stored_operation,
                    )
            if exc.code == "not_registered":
                if await self.lifecycle.sync_retirement(session):
                    raise self.bindings.retired_error() from None
                if session.member_id is not None:
                    await self._verify_member(session)
            elif (
                exc.code == "not_found" and method not in _hidden_rooms.METHODS
                # For any session, registered or not. Without an open stream, the check
                # runs when the next one opens.
                and (check := self._hidden_checks.get(session.identity)) is not None
                and str(params.get("room_id", "")).lower() in self._notices.hidden_rooms(session.scope)
            ):
                check.set()
            explained = _hidden_rooms.explained(method, params, exc)
            if explained is exc:
                raise
            raise explained from None
        # Legacy work started before the first member read can finish in the
        # same approved session. Work with a captured actor must match exactly.
        self.bindings.require_binding(session, revision)
        if method == "ack_board":
            self.invalidate_rooms(session, params["room_id"])
            session.inbox_changed.set()
        elif method == "publish_board":
            for reader in self._sessions.values():
                self.invalidate_rooms(reader, params["room_id"])
        elif method in ("create_room", "create_linked_room", "join_room"):
            self._room_revision += 1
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
            self.delivery.remember_members(session.scope, result["members"])
        self._remember_rooms(session, method, result)
        self.delivery.note_session_activity(session, method, params, result)
        if method in ("send_message", "send_dm") and isinstance(result, dict):
            # The answer to sending has no reader, so it says nothing about one
            # (same-account-orders.md#the-servers-statement).
            result = {name: value for name, value in result.items() if name != "same_account"}
        return result

    async def _dispatch_operation(self, session, revision, binding, method, operation, params, durable):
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
        # A durable command reads the capability itself: an earlier one may be unresolved.
        if _hidden_rooms.concerns(method, params) and not durable:
            await self._require_hidden_rooms(session, revision, binding)
        if method == "publish_board":
            # The durable command, shared with the Console, calls this field `version`.
            params = {**params, "version": params["expected_version"]}
            del params["expected_version"]
        if durable:
            result = await self._dispatch_room_command(session, method, params)
            if result is None and method in {
                "handoff_room_leadership",
                "confirm_room_leadership",
                "invite_to_room",
                "publish_board",
                "revoke_room_invitation",
            }:
                raise ClientError(
                    "unsupported_capability",
                    f"The Server does not advertise the durable {method} command; upgrade the Server.",
                )
        else:
            result = None
        self.bindings.require_binding(session, revision)
        if result is None and operation.verb == "GET":
            result = await self._upstream.request(
                operation.verb, path, binding.member_token, query=fields
            )
        elif result is None:
            result = await self._upstream.request(
                operation.verb, path, binding.member_token, body=fields or None
            )
        if (
            method == "list_tasks"
            and "inactive_for" in fields
            and (
                not isinstance(result, dict)
                or result.get("inactive_for") != fields["inactive_for"]
            )
        ):
            # A Server without the filter ignores it and returns every open task.
            raise ClientError(
                "unsupported_capability",
                "The Server does not filter tasks by inactivity; upgrade the Server.",
            )
        return result

    async def _require_hidden_rooms(self, session, revision, binding):
        await _hidden_rooms.require_offered(partial(
            self._upstream.request, "GET", "/sync/capabilities", binding.member_token
        ))
        self.bindings.require_binding(session, revision)

    async def _owner_room_request(self, session, method, params):
        """One room request the Client owner makes as an approved session's member."""
        operation = OPERATIONS[method]
        self._require_transport(method, params)
        durable = self._room_commands is not None and self._room_commands.supports(method)
        await self._verify_member(session)
        self.bindings.require_binding(session)
        revision = session.revision if session.member_id is not None else None
        try:
            result = await self._dispatch_operation(
                session, revision, session.binding, method, operation, params, durable
            )
        except ClientError as exc:
            raise _hidden_rooms.explained(method, params, exc) from None
        self.bindings.require_binding(session, revision)
        if method == "create_room":
            self._room_revision += 1
        self._remember_rooms(session, method, result)
        return result

    # Hidden rooms the account can no longer see ------------------------------

    def _remember_rooms(self, session, method, result):
        """Keep a room's name for notices, and that it is hidden, from what the Server answered."""
        if method in ("create_room", "create_linked_room", "join_room"):
            self.delivery.remember_room(session.scope, result)  # hidden or not, with its name
            return
        if method in ("list_rooms", "list_joinable_rooms"):
            self._notices.remember_hidden_rooms(session.scope, _hidden_rooms.hidden_ids(result.get("rooms")))

    async def _watch_hidden_rooms(self, session, request, wake):
        """Forget hidden rooms that this session's account can no longer see, and unmark opened ones.

        The Server does not tell a revoked account (room-visibility.md#callers).
        """
        while True:
            wake.clear()
            try:
                if not await self._forget_unseen_rooms(session, request):
                    return
            except (ClientError, *_FORGET_FAILURES):
                pass  # Nothing is deleted on doubt; the next check asks again.
            with suppress(TimeoutError):
                await asyncio.wait_for(wake.wait(), timeout=_hidden_rooms.CHECK_INTERVAL)

    async def _forget_unseen_rooms(self, session, request):
        """Check once. False when this Server has no hidden rooms to check."""
        token = session.binding.member_token

        async def get(path, query):
            return await request("GET", path, token, query=query)

        try:
            if not _hidden_rooms.offered(await get("/sync/capabilities", {})):
                return False
        except ClientError as exc:
            if exc.code == "not_found":
                return False
            raise
        notices, scope = self._notices, session.scope
        self._adopt_hidden_rooms(session)
        before = notices.hidden_marks()  # A later mark is newer than what this check is told.
        rooms = (await get("/rooms", {}))["rooms"]
        joined = {room["room_id"].lower() for room in rooms}
        marked = _hidden_rooms.hidden_ids(rooms)
        notices.remember_hidden_rooms(scope, marked)
        self._unmark_opened_rooms(session, joined - marked, before)
        # Joined and not marked as hidden. Rooms elsewhere are looked up one at a time.
        notices.remember_looked_up_rooms(scope, joined & notices.unplaced_rooms(scope))
        hidden = notices.hidden_rooms(scope)
        for room_id in sorted((hidden | notices.unplaced_rooms(scope)) - joined):
            room = await _hidden_rooms.look_up(get, room_id)
            if room is None and room_id in hidden:
                try:
                    self._forget_room(session, room_id)
                except sqlite3.OperationalError:
                    raise  # A locked file: every other room would wait for it as long as this one.
                except _FORGET_FAILURES:
                    pass  # Its mark stays for the next check.
            elif room is not None and _hidden_rooms.hidden_ids([room]):
                notices.remember_hidden_rooms(scope, {room_id})
            else:
                if room is not None:
                    self._unmark_opened_rooms(session, {room_id}, before)
                # Ordinary, or gone and never known to be hidden: what is stored stays.
                notices.remember_looked_up_rooms(scope, {room_id})
        return True

    def _unmark_opened_rooms(self, session, room_ids, before):
        """The Server named these rooms as ordinary ones, so nothing about them is deleted any more.

        The marks of ended sessions go too, or the next check would take them over again.
        """
        self._notices.unmark_hidden_rooms(session.scope, room_ids, before)
        for room_id, ended in self._ended_hidden_rooms(session.owner_id).items():
            if room_id in room_ids:
                for scope, _member_id in ended:
                    self._notices.unmark_hidden_rooms(scope, {room_id}, before)

    def _forget_room(self, session, room_id):
        # The mark goes last: whatever fails before that is done again by the next check.
        if not self._notices.forget_room(
            session.scope, room_id, server_url=self.bindings.state_profile,
            member_id=session.member_id, identity=session.identity,
        ):
            return  # a wake is in progress; the next check tries again
        self._room_access_ended(session, room_id, archived=True)
        if self._forget_saved_room is not None:
            self._forget_saved_room(room_id)
        # A list belongs to an account, so its members whose sessions ended lost the room too.
        for scope, member_id in self._ended_hidden_rooms(session.owner_id).get(room_id, ()):
            if self._notices.forget_room(
                scope, room_id, server_url=self.bindings.state_profile, member_id=member_id,
                identity=(None, None),
            ):
                self._notices.forget_room_kind(scope, room_id)
        self._notices.forget_room_kind(session.scope, room_id)

    def _live_sessions(self):
        return [
            session for session in self._sessions.values()
            if not session.unbound and session.displaced_info is None
        ]

    def _ended_hidden_rooms(self, owner):
        if owner is None:
            return {}
        return self._notices.ended_hidden_rooms({session.scope for session in self._live_sessions()}, owner)

    def _adopt_hidden_rooms(self, session):
        """Look after the hidden rooms that only an ended session of the same account remembers."""
        rooms = set(self._ended_hidden_rooms(session.owner_id))
        for other in self._live_sessions():
            if rooms and other.owner_id == session.owner_id:
                rooms -= self._notices.hidden_rooms(other.scope)
        self._notices.remember_hidden_rooms(session.scope, rooms)

    def _erase_unwatched_rooms(self):
        """Take the hidden rooms of accounts without a session out of the saved Workspace.

        No session is left that could ask the Server whether the account still sees them. A
        room that a live session remembers stays, because that session looks after it.
        """
        if self._forget_saved_room is None:
            return
        live = self._live_sessions()
        scopes = {session.scope for session in live}
        watched = {session.owner_id for session in live} - {None}
        failed = False
        try:
            remembered = set().union(*map(self._notices.hidden_rooms, scopes))
            unwatched = [
                (room_id, ended) for owner in self._notices.hidden_room_owners() - watched
                for room_id, ended in self._notices.ended_hidden_rooms(scopes, owner).items()
                if room_id not in remembered
            ]
        except _FORGET_FAILURES:
            unwatched, failed = [], True
        for room_id, ended in unwatched:
            try:
                self._forget_saved_room(room_id)
                for scope, _member_id in ended:
                    self._notices.forget_idle_room_kind(scope, room_id)
            except sqlite3.OperationalError:
                failed = True  # A locked file: every other room would wait for it as long as this one.
                break
            except _FORGET_FAILURES:
                failed = True  # Its mark stays, and the other rooms still go.
        if failed:
            logging.getLogger(__name__).warning("The saved Console Workspace could not be cleaned; the next start tries again")

    async def _check_retirement(self, session):
        if self.bindings.suspended(session):
            if await self.lifecycle.sync_retirement(session):
                raise self.bindings.retired_error()
            if self.bindings.suspended(session):
                raise self.bindings.retirement_pending_error()

    def _local_messages(self, key, method, params, session_ref, is_owner):
        commands = self._room_commands
        if is_owner and session_ref is not None:
            raise ClientError("invalid_request", "Owner requests cannot select a chat session")
        if not is_owner and session_ref is None:
            if not self.bindings.knows_key(key):
                raise _joining.unknown_key()
            if method == "message_controls" and not params:
                return {"methods": []}
            raise ClientError("not_found", "No matching local message.")
        binding = None if is_owner else self.bindings.local_message_binding(key, session_ref)
        methods = ["message_status", "messages"] if is_owner else ["message_status"]
        if method == "message_controls" and not params:
            return {"methods": methods if commands is not None else []}
        if method not in methods:
            raise ClientError("invalid_request", "Invalid local message method")
        operation = (OWNER_OPERATIONS if is_owner else OPERATIONS)[method]
        if not valid_params(operation, params):
            raise ClientError("invalid_request", "Invalid local message parameters")
        if commands is None:
            raise ClientError("unsupported_capability", "Local message status is unavailable")
        if not is_owner:
            return commands.message_status(binding, **params)
        scopes = self.bindings.message_owner_scopes()
        profile = self.bindings.server_profile
        if method == "message_status":
            return commands.owner_messages(profile, scopes, operation_ref=params["operation_ref"])
        if params.keys() == IDENTITY.keys():
            identity = (params["harness_instance_id"], params["session_key"])
            return commands.owner_messages(profile, scopes, binding=self.bindings.console_id(identity))
        if params.keys() == {"member_id"}:
            return commands.owner_messages(profile, scopes, member_id=params["member_id"].lower())
        raise ClientError("invalid_request", "Select one binding or one member")

    async def _owner(self, method, params):
        operation = OWNER_OPERATIONS.get(method)
        if operation is None or not valid_params(operation, params):
            raise ClientError("invalid_request", "Invalid owner method or parameters")
        if method == "sessions":
            report = {"sessions": self.lifecycle.session_report()}
            if not self.bindings.worker_history_available(recheck=True):
                report["worker_history_unavailable"] = True
            if warning := self.bindings.launcher_warning():
                report["launcher_warning"] = warning
            return report
        if method == "server_address":
            return {"server": self.bindings.server_label}
        if method == "worker_status":
            return self.worker_manager.status()
        if method == "session_origins":
            return await self.bindings.session_origins()
        identity = (params["harness_instance_id"], params["session_key"])
        if retired := self.bindings.retired.get(identity):
            if method == "retire_session" and self.lifecycle.visible_retired(retired):
                return self.lifecycle.retirement_receipt(retired)
            raise self.bindings.retired_error()
        if identity in self.bindings.pending_retirements and method != "retire_session":
            raise self.bindings.retired_error()
        session = self._sessions.get(identity)
        if session is not None and method != "retire_session":
            await self._check_retirement(session)
        if method in {"leave_session_room", "retire_session"}:
            return await self._session_action(identity, params.get("room_id"))
        if method in {"create_hidden_room", "session_room_visible_to"}:
            if session is None:
                raise ClientError("not_found", "Unknown or unapproved session")
            request = {name: value for name, value in params.items() if name not in IDENTITY}
            return await self._owner_room_request(
                session, "create_room" if method == "create_hidden_room" else "room_visible_to", request
            )
        if method == "decide_session":
            return self.bindings.decide_session(
                identity, params["state"], owner_decision=params.get("owner_decision", False)
            )
        if method == "record_session_origin":
            try:
                return await self.bindings.record_session_origin(
                    identity,
                    params["origin"],
                    params["expected_member_id"],
                    requester_member_id=params.get("requester_member_id"),
                )
            except ClientError as exc:
                raise ClientError(
                    exc.code, f"Session {identity[0]} {identity[1]}: {exc.message}",
                    reason=exc.reason, disposition=exc.disposition,
                ) from None
        if session is None:
            raise ClientError("not_found", "Unknown or unapproved session")
        if method == "release_session":
            return await self.bindings.release_binding(
                session, self.lifecycle.sync_retirement, owner=True, owner_override=params.get("owner_override", False),
                discard_credential=params.get("discard_credential", False),
            )
        if method == "bind_session":
            return await self.bindings.connect_binding(
                session, params["member_id"], self.lifecycle.sync_retirement, owner=True,
                force=params.get("force", False), connect_wake=params.get("connect_wake", True),
                owner_override=params.get("owner_override", False),
            )
        if method == "set_dm_wake":
            return self.bindings.set_dm_wake_permissions(
                session, params["senders"], all_senders=params.get("all_senders", False)
            )
        return self.bindings.set_wake_permissions(identity, params["rooms"], params["senders"])

    async def _session_action(self, identity, room_id, membership_id=None):
        if pending := self.bindings.pending_retirements.get(identity):
            if room_id is not None:
                raise self.bindings.retired_error()
            session, receipt = pending
            if expected_actor.get() is not None:
                require_expected_actor(self._console_id(identity), session)
                active = self._sessions.get(identity)
                if ((active is not None and active is not session) or
                        not isinstance(receipt.get("member_id"), str) or
                        receipt["member_id"].lower() != session.member_id):
                    raise ClientError("member_identity_changed", "Local actor changed")
            return await self.lifecycle.retire(session)
        session = self._sessions.get(identity)
        if session is None:
            raise ClientError("not_found", "Unknown or unapproved session")
        if room_id is None:
            return await self.lifecycle.retire(session)
        durable = self._room_commands is not None and self._room_commands.supports("leave_room")
        if session.member_id is not None or durable or self.bindings.signed_in_console:
            await self._verify_member(session)
        require_expected_actor(self._console_id(identity), session)
        if expected_actor.get() is not None and self._sessions.get(identity) is not session:
            raise ClientError("member_identity_changed", "Local actor changed")
        self.bindings.require_binding(session)
        revision = session.revision
        result = None
        if durable:
            params = {"room_id": room_id, "notify": True}
            if membership_id is not None:
                params["membership_id"] = membership_id
            result = await self._dispatch_room_command(session, "leave_room", params)
            self.bindings.require_binding(session, revision)
        if result is None:
            result = await self._leave_session(session, room_id, membership_id, revision)
        self.bindings.require_binding(session, revision)
        self._room_access_ended(session, room_id)
        event_id = result.get("departure_event_id")
        if is_integer(event_id, 1, 2**63 - 1):
            self.inbox.record_departure(session.scope, event_id, room_id)
            self._start_worker(session, self.delivery.deliver_departure(session, room_id, event_id))
        session.inbox_changed.set()
        return {"room_id": room_id}

    async def _leave_session(self, session, room_id, membership_id, revision):
        if membership_id is None:
            listing = await self._upstream.request(
                "GET", "/rooms", session.binding.member_token,
                query={"include_membership": "true"},
            )
            self.bindings.require_binding(session, revision)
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

    def _console_id(self, identity):
        return self.bindings.console_id(identity)

    def _console_identity(self, session_id: str) -> tuple[str, str] | None:
        """The identity behind a Console session ID, among the sessions this Client knows."""
        known = {*self._sessions, *self.bindings.retired, *self.bindings.pending_retirements}
        known.update(
            (row["harness_instance_id"], row["session_key"]) for row in self._notices.sessions()
        )
        return next((identity for identity in known if self._console_id(identity) == session_id), None)

    def console_retired_sessions(self) -> list[dict]:
        return self.lifecycle.console_retired_sessions() if self.secure_private else []

    def console_pending_retirement_binding(self, session_id):
        for identity, (session, receipt) in self.bindings.pending_retirements.items():
            if self._console_id(identity) != session_id:
                continue
            active = self._sessions.get(identity)
            if ((active is not None and active is not session) or
                    not isinstance(receipt.get("member_id"), str) or
                    receipt["member_id"].lower() != session.member_id):
                return None
            return session.member_id, session.revision, session.binding.member_token
        return None

    async def console_session_action(
        self, session_id: str, room_id: str | None, membership_id: str | None
    ) -> dict:
        if room_id is not None:
            self._require_transport("leave_room", {"room_id": room_id})
        if room_id is None:
            for identity, profile in self.bindings.retired.items():
                if self._console_id(identity) == session_id and self.lifecycle.visible_retired(profile):
                    expected = expected_actor.get()
                    if expected is not None and profile.get("member_id") != expected[1]:
                        raise ClientError("member_identity_changed", "Local actor changed")
                    return {"state": "ready", **self.lifecycle.retirement_receipt(profile)}
        for identity in self._sessions.keys() | self.bindings.pending_retirements.keys():
            if self._console_id(identity) == session_id:
                expected = expected_actor.get()
                if expected is not None:
                    pending = self.bindings.pending_retirements.get(identity)
                    session = pending[0] if pending is not None else self._sessions.get(identity)
                    active = self._sessions.get(identity)
                    if (session is None or (pending is not None and (
                            (active is not None and active is not session) or
                            not isinstance(pending[1].get("member_id"), str) or
                            pending[1]["member_id"].lower() != session.member_id)) or
                            (session_id, session.member_id, session.revision, session.binding.member_token) != expected):
                        raise ClientError("member_identity_changed", "Local actor changed")
                result = await self._session_action(identity, room_id, membership_id)
                return {"state": "ready", **result}
        raise ClientError("not_found", "Unknown or unapproved session")

    async def console_remove_session(self, session_id: str) -> dict:
        """The owner's rejection of one chat: what `teamup-client sessions reject` decides.

        Only this decision: the Console cannot approve a session (joining.md).
        """
        identity = self._console_identity(session_id)
        if identity is None:
            raise ClientError("not_found", "Unknown session")
        return await self._owner("decide_session", {
            "harness_instance_id": identity[0], "session_key": identity[1], "state": "rejected",
        })

    async def console_sessions_seen(self, session_ids: list[str]) -> dict:
        """What the page showed in My sessions is marked as seen (joining.md).

        An ID this Client doesn't know is skipped; a chat that joins later is not marked.
        """
        identities = [
            identity for identity in map(self._console_identity, session_ids) if identity is not None
        ]
        self._notices.mark_admissions_seen(identities)
        return {"state": "ready"}

    async def console_retired_history(
        self,
        session_id: str,
        *,
        after: int | None = None,
        kind: str | None = None,
        conversation: str | None = None,
        before: int | None = None,
    ) -> dict:
        if not self.secure_private:
            return {"state": "private_transport_unavailable"}
        return await self.lifecycle.console_retired_history(session_id, after=after, kind=kind, conversation=conversation, before=before)

    async def console_maintenance_notice(self) -> dict:
        return await self.lifecycle.console_maintenance_notice()

    async def console_access(self, *, private: bool = False) -> dict:
        return await self.lifecycle.console_access(private=private)

    async def console_admin_session(self) -> dict:
        return await self.lifecycle.console_admin_session()

    async def console_wake_settings(self, enabled: bool | None = None) -> dict:
        if not self.bindings.signed_in_console:
            return {"state": "unavailable"}
        if enabled is None:
            enabled = self._notices.console_wake_enabled()
        else:
            self._notices.set_console_wake_enabled(enabled)
            for session in self._sessions.values():
                self.delivery.wake_policy_changed(session)
                session.reachability_changed.set()
        return {"state": "ready", "enabled": enabled}

    def console_workspace_revision(self) -> int:
        """Identify locally observed changes that require a fresh Workspace inventory."""
        return self.bindings.revision + self._room_revision

    def console_read_interrupted(self, session_id: str, revision: int | None) -> bool:
        return self.lifecycle.console_read_interrupted(session_id, revision)

    def console_inactive_read_errors(self) -> set[str]:
        return self.lifecycle.console_inactive_read_errors()

    def console_saved_binding_denied(self, members: dict[str, str | None]) -> bool:
        return self.lifecycle.console_saved_binding_denied(members)

    def console_bindings_pending(self) -> bool:
        return "unavailable" in self.console_inactive_read_errors()

    def console_sessions(self) -> tuple[ConsoleSession, ...]:
        return self.bindings.console_sessions() if self.secure_private else ()

    def console_secure_private(self, session_id: str) -> bool:
        """The private path that `binding_status.secure_private` reports for a Console session.

        This Coordinator answers `secure_private: True` only for the native
        sessions it currently serves; anything else, including a session it no
        longer serves, has no confirmed private path for a Console read.
        """
        return self.secure_private and any(session.id == session_id for session in self.bindings.console_sessions())

    def _release_enabled(self, session) -> bool:
        return bool(
            self.bindings.signed_in_console and session.owner_id
            and self._notices.codex_owner_release(session.owner_id)
        )

    async def _release_owner(self) -> str:
        if self.bindings.signed_in_console:
            owner = await self.verify_console_account(include_session_status=True)
            if owner:
                return owner
        raise ClientError("forbidden", "Sign in as the Workspace owner")

    async def console_codex_owner_release(self, enabled: bool | None = None) -> dict:
        if not self.bindings.signed_in_console:
            return {"state": "unavailable"}
        owner = await self._release_owner()
        if enabled is not None:
            self.delivery.invalidate_release_reviews()
        return {"state": "ready", "enabled": self._notices.codex_owner_release(owner, enabled)}

    def _check_release_actor(self, session_id, session, owner):
        if session is None or self.bindings.console_session(session_id) is not session:
            raise ClientError("member_identity_changed", "Local actor changed")
        require_expected_actor(session_id, session)
        if session.owner_id != owner or not self._release_enabled(session):
            raise ClientError("forbidden", "Owner release unavailable")
        self.bindings.require_binding(session)

    async def _release_actor(self, session_id):
        owner = await self._release_owner()
        session = self.bindings.console_session(session_id)
        self._check_release_actor(session_id, session, owner)
        await self._console_actor(session_id)
        self._check_release_actor(session_id, session, owner)
        return session, owner

    async def console_release_review(self, session_id: str) -> dict:
        session, owner = await self._release_actor(session_id)
        try:
            result = await self.delivery.review_release(session, owner)
        except (ClientError, OSError, sqlite3.Error):
            result = {"state": "blocked", "eligible": False}
        self._check_release_actor(session_id, session, owner)
        return result

    async def console_release_chat(
        self, session_id: str, token: str, no_turn_running: bool, responsibility: bool
    ) -> dict:
        session, owner = await self._release_actor(session_id)
        try:
            result = await self.delivery.release_chat(session, owner, token, no_turn_running, responsibility)
        except (ClientError, OSError, sqlite3.Error):
            result = {"state": "blocked", "released": False}
        self._check_release_actor(session_id, session, owner)
        return result

    def console_earlier_chat_blocked(self, session_id: str) -> bool:
        session = self.bindings.console_session(session_id)
        if session is None:
            return False
        target = self.bindings.wake_target(session.identity)
        return bool(target and target.member_id and self._notices.earlier_chat_blocked(
            target.scope, target.binding_epoch, target.lease.dispatch_key if target.lease else b""
        ))

    def console_wake_diagnosis(self, session_id: str) -> dict:
        session = self.bindings.console_session(session_id)
        status = self.delivery.wake_delivery(
            session.identity, release_enabled=self._release_enabled(session)
        ) if session else None
        if status and status["state"] == "reconciling":
            return {"state": "reconciling", "action": status["action"]}
        if status and "reason" in status:
            return {"reason": status["reason"], "action": status["action"]}
        return {}

    def console_wake_unconfirmed(self, session_id: str) -> bool:
        session = self.bindings.console_session(session_id)
        return session is not None and self.delivery.wake_unconfirmed(session.identity)

    # Workers ----------------------------------------------------------------

    def _start_worker(self, session, coroutine):
        task = asyncio.create_task(coroutine)
        self._workers.add(task)
        session.workers.append(task)

        def finished(_):
            self._workers.discard(task)
            if task in session.workers:
                session.workers.remove(task)

        task.add_done_callback(finished)

    def start_session(self, session):
        if not self.secure_private:
            return
        if (session.unbound or session.displaced_info is not None) and session.pending_bind is None:
            return
        # Install the first gate before any delivery worker can begin waiting.
        ready = self.delivery.connecting(session)
        self._start_worker(session, self._watch(session.binding, session, ready))
        for worker in (self.delivery.announce_loop, self.delivery.deliver_loop, self._publish_presence):
            self._start_worker(session, worker(session.binding, session))

    def stop_session(self, session):
        for worker in session.workers:
            worker.cancel()
        session.workers.clear()
        self.delivery.disconnected(session)
        if self.bindings.wake_target(session.identity) is None:
            self.delivery.forget_session(session.identity, session.scope, session.binding_epoch)
        self._erase_unwatched_rooms()

    @asynccontextmanager
    async def watching_inboxes(self):
        self.bindings.set_watching(True)
        for session in self._sessions.values():
            self.start_session(session)
        self._erase_unwatched_rooms()
        releases = asyncio.create_task(self.bindings.release_rejected_sessions())
        self._workers.add(releases)
        releases.add_done_callback(self._workers.discard)
        try:
            yield
        finally:
            self.bindings.set_watching(False)
            workers = tuple(self._workers)
            for worker in workers:
                worker.cancel()
            await asyncio.gather(*workers, return_exceptions=True)

    async def _watch(self, binding, session, ready=None):
        delay = 0.25
        rejected_delay = MEMBER_REJECTION_RETRY_SECONDS
        while True:
            rejected = accepted = False
            try:
                if self.bindings.suspended(session):
                    await self.lifecycle.sync_retirement(session)
                else:
                    profile = await self._verify_member(session, ask=True)
                    if binding is not session.binding:
                        return
                    accepted = True
                    watcher: ChangeWatcher = self._watcher(binding.member_token)
                    async with watcher.watch_changes() as signals:
                        if binding is not session.binding:
                            return
                        self._reachability_supported = True
                        watch_marks = getattr(self._room_commands, "watch_marks", None)
                        marks = watch_marks(self._binding(session)) if watch_marks else nullcontext()
                        async with marks as report_marks:
                            if ready is None:
                                ready = self.delivery.connecting(session)
                            probe = asyncio.create_task(self._negotiate(session, ready, profile, report_marks))
                            try:
                                await self._watch_stream(binding, session, signals)
                            finally:
                                self.delivery.disconnected(session, ready)
                                ready = None
                                probe.cancel()
                                await asyncio.gather(probe, return_exceptions=True)
                    delay = 0.25
            except ClientError as exc:
                rejected = exc.code in MEMBER_REJECTIONS
                if exc.code in ("not_registered", "unauthorized") and session.member_id is not None:
                    # The Server refused this member, so its reads end now instead of retrying.
                    self.bindings.suspend_binding(
                        session, inconsistent=session.inconsistent, retryable=False
                    )
                if accepted and not session.identity_ready.is_set():
                    # It worked when this round began, so learn now how it ended (#918).
                    with suppress(ClientError, OSError, OverflowError, sqlite3.Error):
                        await self.bindings.learn_end(session, self.lifecycle.sync_retirement)
            except (OSError, OverflowError, sqlite3.Error):
                pass
            finally:
                # A first attempt can end before the stream opens.
                if ready is not None:
                    self.delivery.disconnected(session, ready)
                    ready = None
            if session.identity in self.bindings.retired or (
                (session.unbound or session.displaced_info is not None) and session.pending_bind is None
            ):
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

    async def _negotiate(self, session, ready, profile, report_marks=None):
        await self.delivery.negotiate(session, ready, profile.get("binding_epoch"), report_marks)
        session.reachability_changed.set()

    async def _watch_stream(self, binding, session, signals):
        request = partial(self._bound_request, session, session.revision)
        contact = self.delivery.contact_for(session.scope)
        if self._room_commands is None:
            await self._drain_with_hints(binding, session, signals, request, contact)
            return
        actor = self._binding(session)
        recovery = asyncio.create_task(self._room_commands.retry_pending(actor))
        try:
            await self._drain_with_hints(binding, session, signals, request, contact)
        finally:
            recovery.cancel()
            await asyncio.gather(recovery, return_exceptions=True)

    def reachability(self, session):
        return self.bindings.reachability(session)

    def _record_wake_outcome(self, session, outcome):
        self.bindings.record_wake_outcome(session.identity, outcome)

    async def _heartbeat(self, binding, report, held_supported):
        if report["state"] == "held":
            if not held_supported:
                report = {**report, "state": "no_driver"}
            return await self._upstream.request(
                "POST", "/presence/heartbeat", binding.member_token, body={"reachability": report},
            )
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
            if report["state"] == "held":
                await self.delivery.ensure_held(session)
            held_supported = self.delivery.supports_held(session)
            try:
                await self._heartbeat(binding, report, held_supported)
            except ClientError as exc:
                if exc.code in ("not_registered", "unauthorized"):
                    # Closing this drain forces the watcher to recheck the member.
                    self.bindings.suspend_binding(
                        session, inconsistent=session.inconsistent, retryable=False
                    )
                    continue
            except OSError:
                pass
            # Renew early when the report changes so the Server sees it promptly.
            while (remaining := renew_at - loop.time()) > 0:
                with suppress(TimeoutError):
                    await asyncio.wait_for(changed.wait(), remaining)
                changed.clear()
                current = self.reachability(session)
                held_changed = report["state"] == "held" and (
                    held_supported != self.delivery.supports_held(session)
                )
                if held_changed or (
                    current != report and (self._reachability_supported or "held" in (current["state"], report["state"]))
                ):
                    spacing = sent_at + REACHABILITY_RENEWAL_SPACING - loop.time()
                    await asyncio.sleep(max(0, min(spacing, renew_at - loop.time())))
                    break

    async def _bound_request(self, session, revision, method, path, token, **kwargs):
        self.bindings.require_binding(session, revision)
        if path == "/inbox" and method == "GET":
            await self.delivery.sync_notifications(session)
            self.bindings.require_binding(session, revision)
            kwargs["query"] = {**kwargs.get("query", {}), **self.delivery.inbox_options(session)}
        result = await self._upstream.request(method, path, token, **kwargs)
        self.bindings.require_binding(session, revision)
        return result

    async def _drain_with_hints(self, binding, session, signals, request, contact=None):
        def room_changed(room_id, *, departed=False):
            if departed:
                self.invalidate_rooms(session, room_id)
            else:
                self._console_room_changed(session, room_id)
        wake = self._hidden_checks[session.identity] = asyncio.Event()
        hidden_rooms = asyncio.create_task(self._watch_hidden_rooms(session, request, wake))
        try:
            await self.inbox.drain_with_hints(
                binding, session, signals, request, contact, room_changed,
                inbox=self._inbox_reader(request, binding.member_token),
            )
        finally:
            # A stream that has replaced this one keeps its own event.
            if self._hidden_checks.get(session.identity) is wake:
                del self._hidden_checks[session.identity]
            hidden_rooms.cancel()
            await asyncio.gather(hidden_rooms, return_exceptions=True)

    async def _watch_task_reminders(self, binding, wake, request):
        await self.inbox.watch_task_reminders(binding, wake, request)

    async def _deliver_catch_up(self, binding, session):
        await self.delivery.deliver_catch_up(binding.member_token, session)

    def _wake_allowed(self, session, notice):
        return self._sessions.get(session.identity) is session and self.bindings.wake_allowed(session.identity, notice)
