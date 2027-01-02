"""Durable room command submission for an approved member binding."""

import asyncio
import json
import sqlite3
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, replace
from hashlib import sha256
from typing import Protocol
from uuid import UUID, uuid4
from weakref import WeakValueDictionary

from . import _hidden_rooms
from ._protocol import is_integer, is_string, is_uuid, wake_event_from_key
from ._room_store import CommandScope, MessageOrigin, RoomStore, StoredCommand
from ._upstream import Request, outcome_unknown, unavailable
from .ipc import ClientError, command_disposition

KINDS = {
    "create_room": "create_room",
    "join_room": "join_room",
    "leave_room": "leave_room",
    "remove_room_member": "remove_member",
    "publish_board": "publish_board",
    "ack_board": "acknowledge_board",
    "send_message": "send_message",
    "create_task": "create_task",
    "join_task": "join_task",
    "report_progress": "record_task_progress",
    "finish_task": "finish_task",
    "handoff_room_leadership": "handoff_leadership",
    "confirm_room_leadership": "confirm_room_leadership",
    "invite_to_room": "invite",
    "revoke_room_invitation": "revoke_invitation",
}
RETRY_KEYS = {
    "send_message": "client_message_id",
    "create_task": "client_task_id",
    "record_task_progress": "client_progress_id",
}
TASKS = {"create_task", "join_task", "record_task_progress", "finish_task"}
# Finish parameters added by task outcomes (room-tasks.md#finish-input).
FINISH_FIELDS = ("outcome", "outcome_reason", "expected_version")
RECEIPT_FIELDS = {
    **{
        kind: {
            "room_id", "membership_id", "member_id", "version", "message_id",
            "task_id", "departure_event_id",
        }
        for kind in (
            "create_room", "join_room", "leave_room", "remove_member",
            "publish_board", "acknowledge_board", "send_message", "create_task",
            "join_task", "record_task_progress", "finish_task",
        )
    },
    "accept_invitation": {"room_id", "membership_id"},
    "handoff_leadership": {
        "room_id", "leader_member_id", "leadership_epoch", "pending", "left"
    },
    "confirm_room_leadership": {"room_id"},
    "invite": {
        "room_id", "invitation_id", "message_id", "dm_id", "expires_at", "status"
    },
    "revoke_invitation": {
        "room_id", "invitation_id", "invitee_member_id", "issuer_member_id",
        "status", "created_at", "expires_at",
    },
}
ACCESS_LOST = {
    "membership_changed",
    "member_identity_changed",
    "member_retired",
    "room_archived",
    "server_generation_changed",
}
BOARD_KINDS = TASKS | {"send_message"}
REVIEWABLE_REJECTIONS = {"board_ack_required", "board_read_required"}
TEMPORARY_AFTER_DISPATCH = {"rate_limited", "binding_cooldown", "wake_in_flight", "sync_reset_required"}
INVALIDATING = {
    "server_generation_changed", "membership_changed", "member_identity_changed", "room_archived",
}
REFUSED_FOR_GOOD = {
    "unsupported_capability",  # Local loss of a required command or field.
    "conflict", "forbidden", "not_found", "not_registered", "unauthorized",
    "invalid_mention", "invalid_request", "invitation_token_retired",
}

# The native send transport also handles other routes. Its other recognized
# errors cannot establish a definitive room-command refusal.
NATIVE_OTHER = {
    "member_retired", "binding_changed", "binding_displaced", "binding_in_use",
    "binding_pinned", "binding_unbound", "session_expired", "session_revoked",
    "private_transport_unavailable", "invalid_peer", "room_has_live_children",
}


def _reason(code: str) -> str:
    if code == "unsupported_capability":
        return "capability_lost"
    if code == "server_generation_changed":
        return "server_restored"
    if code == "membership_changed":
        return code
    if code in ACCESS_LOST or code in {
        "forbidden", "not_found", "unauthorized", "not_registered", "binding_changed",
        "binding_displaced", "binding_unbound", "session_expired", "session_revoked",
    }:
        return "access_lost"
    return "server_conflict" if code == "conflict" else code


RECONNECT_LIMIT = 16


class Binding(Protocol):
    @property
    def server_profile(self) -> str: ...

    @property
    def account_id(self) -> str: ...

    @property
    def member_id(self) -> str: ...

    @property
    def token(self) -> str: ...


@dataclass(frozen=True)
class Membership:
    identifier: str | None
    revision: int


def captures(kind: str) -> tuple[str, ...]:
    if kind == "create_room":
        return ()
    if kind in {"join_room", "accept_invitation"}:
        return ("membership_revision",)
    if kind in {"remove_member", "publish_board"}:
        return ("membership_id", "expected_leadership_epoch")
    if kind in TASKS or kind == "send_message":
        return ("membership_id", "expected_board_version")
    return ("membership_id",)


def intent_targets(kind: str, fields: dict) -> dict:
    parameters = fields.copy()
    if kind in {"remove_member", "handoff_leadership"}:
        for key in ("member_id", "membership_id"):
            if key in parameters:
                parameters["target_" + key] = parameters.pop(key)
    return parameters


def capture_context(kind: str, fields: dict, membership: Membership, metadata: dict) -> dict:
    parameters = intent_targets(kind, fields)
    for name in captures(kind):
        if name == "membership_revision":
            value: int | None = membership.revision
        elif name == "membership_id":
            if kind == "leave_room" and parameters.get(name, membership.identifier) != membership.identifier:
                raise ClientError("membership_changed", "The room membership changed")
            if membership.identifier is None:
                raise ClientError("not_found", "Resource missing or inaccessible")
            parameters[name] = membership.identifier
            continue
        elif name == "expected_leadership_epoch":
            value = metadata.get("leadership_epoch")
            if not is_integer(value, 1):
                raise ClientError("forbidden", "The acting member has no room leadership")
        else:
            value = metadata.get("current_board_version")
            if not is_integer(value, 1):
                raise unavailable()
        parameters.setdefault(name, value)
    return parameters


def _message_origin(binding: Binding) -> MessageOrigin | None:
    identity = getattr(binding, "session_id", None)
    epoch = getattr(binding, "binding_epoch", None)
    incarnation = getattr(binding, "incarnation", None)
    kind = getattr(binding, "chat_kind", None)
    if identity and incarnation and kind and type(epoch) is int and epoch > 0:
        return MessageOrigin(identity, epoch, _fingerprint([incarnation, kind]))
    return None


def _fingerprint(value) -> str:
    wire = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return sha256(wire.encode()).hexdigest()


def _intent_parameters(kind: str, supplied: dict) -> dict:
    fields = {key: value for key, value in supplied.items() if key != "room_id"}
    for key in ("member_id", "task_id"):
        if key in fields:
            fields[key] = fields[key].lower()
    if kind == "send_message":
        primary = fields.pop("mention_member_id", None)
        targets = fields.pop("mention_member_ids", None)
        if primary is not None and targets is not None:
            raise ClientError("invalid_request", "Provide one form of mention targets")
        targets = [
            member.lower() for member in (targets or ([primary] if primary else []))
        ]
        if len(targets) == 1:
            fields["mention_member_id"] = targets[0]
        elif targets:
            fields["mention_member_ids"] = targets
    elif kind == "create_task":
        addresses = fields.pop("addressed_member_ids", None)
        if addresses:
            fields["addressed_member_ids"] = sorted(
                member.lower() for member in addresses
            )
        if fields.get("description") is None:
            fields.pop("description", None)
        assignment = fields.pop("assignment", None)
        if assignment is not None:
            fields["assignment"] = {
                key: value for key, value in assignment.items() if value is not None
            }
    elif kind == "finish_task":
        # An unset field is omitted, never null: a plain finish keeps the intent and
        # the wire form it had before outcomes existed.
        for key in FINISH_FIELDS:
            if fields.get(key) is None:
                fields.pop(key, None)
    elif kind == "create_room":
        fields.setdefault("history_policy", "since_joining")
    elif kind == "handoff_leadership":
        for key in ("target_member_id", "target_membership_id"):
            if key in fields:
                fields[key] = fields[key].lower()
    elif kind == "leave_room" and fields.get("notify") is False:
        fields.pop("notify")
    return fields


def _describe(error: ClientError, command: StoredCommand | None = None) -> ClientError:
    """Describe only this caller's operation, never a competing slot owner."""
    code = error.code
    if command is not None:
        state = command.state
        reason = command.reason
        held = not command.blocked and state in {"unknown", "never_sent", "temporary"}
        retry = command.request is not None and (not command.blocked or command.board_recovery)
        if state == "confirmed":
            reason = reason or "confirmed"
        elif state == "unknown":
            reason = reason or "outcome_unknown"
        elif state == "never_sent":
            reason = "not_sent"
    else:
        held = False
        retry = code in {"command_pending", "unavailable", "rate_limited", "board_ack_required", "board_read_required"}
        state = "temporary" if retry else "refused"
        reason = "key_mismatch" if code == "conflict" else _reason(code)
        if code == "command_result_unavailable":
            state, reason = "confirmed", "confirmed"
        elif code == "command_outcome_unknown":
            state, reason = "unknown", "outcome_unknown"
    error.stored_operation = command.operation_id if command else None
    error.disposition = command_disposition({
        "state": state, "reason": reason or "legacy_unclassified", "holds_slot": held, "can_retry": retry,
    })
    return error


def _blocked(command: StoredCommand) -> ClientError:
    if command.receipt is not None:
        return _result_unavailable()
    if command.state == "refused" and command.refusal_code:
        return ClientError(command.refusal_code, "The original command was refused. Do not resend.")
    if command.state == "unknown":
        if command.board_recovery:
            return ClientError("command_outcome_unknown", "The room command outcome is unknown. Do not post again. "
                               "Review and acknowledge the Board before exact recovery.")
        action = "Recovery has ended." if command.blocked else "Recover only the exact original request."
        return ClientError("command_outcome_unknown", f"The room command outcome is unknown. Do not post again. {action}")
    return ClientError(
        "command_blocked", "The room command was blocked before dispatch"
    )


def _creates_hidden(command: StoredCommand) -> bool:
    return command.request is not None and "visible_to" in command.request["parameters"]


def _outcomes_unsupported() -> ClientError:
    return ClientError(
        "unsupported_capability",
        "The Server does not record task outcomes; upgrade the Server.",
    )


def _result_unavailable() -> ClientError:
    return ClientError(
        "command_result_unavailable",
        "The command committed but its result is unavailable. Do not resend.",
    )


def _pending() -> ClientError:
    return ClientError(
        "command_pending",
        "The room has an unresolved command. This request was not queued. Wait for the earlier command.",
    )


def _command_not_sent() -> ClientError:
    return ClientError(
        "command_not_sent",
        "The room command was not sent; retry with the same request key",
    )


@dataclass(frozen=True)
class PendingMessage:
    fields: dict
    close: Callable[[], Awaitable[None]]


def _no_message() -> ClientError:
    return ClientError("not_found", "No matching local message.")


def _message_status(row: sqlite3.Row, current: bool) -> dict:
    """Project only public evidence, including writes by a pre-upgrade Client."""
    reason = row["reason"]
    if row["confirmed"]:
        state, reason = "confirmed", "confirmed"
    elif row["blocked"] and reason in (None, "legacy_unclassified", "unavailable"):
        # A still-open old writer may have set only the block bit.
        state = "unknown" if row["attempts"] else "refused"
        reason = "legacy_unclassified"
    elif row["rejection"] or row["state"] == "refused":
        state, reason = "refused", reason or row["rejection"]
    elif row["attempts"]:
        state = "unknown"
        reason = reason or "outcome_unknown"
    elif row["blocked"]:
        state = "never_sent" if reason == "withdrawn" else "refused"
    elif row["state"] == "temporary":
        state, reason = "temporary", "unavailable"
    else:
        state, reason = "never_sent", "not_sent"
    held = not (row["blocked"] or row["confirmed"] or row["rejection"])
    retry = bool(current and row["retained"] and not row["confirmed"]
                 and (not row["blocked"] or reason == "board_changed"))
    value = command_disposition({
        "state": state, "reason": reason or "legacy_unclassified",
        "holds_slot": held, "can_retry": retry,
    })
    if value is None:
        raise unavailable()
    value.update(can_withdraw=False, can_stop_trying=False)
    value["operation_ref"] = str(UUID(row["operation_ref"])) if current else None
    return value


@dataclass
class _MarkSupport:
    offered: bool = False
    version: int = 0

    def initial_answer(self, offered: bool) -> None:
        # A room preflight or marked rejection may have superseded the probe.
        if self.version == 0:
            self.observe(offered)

    def observe(self, offered: bool) -> None:
        self.version += 1
        self.offered = offered


def _mark_refused(error: ClientError) -> bool:
    return error.http_status == 422 and error.code == "invalid_request"


class RoomCommands[ActiveBinding: Binding]:
    def __init__(
        self,
        store: RoomStore,
        request: Request,
        binding_current: Callable[[ActiveBinding], bool],
        may_mark: Callable[[ActiveBinding], bool] | None = None,
    ):
        self._store = store
        self._request = request
        self._binding_current = binding_current
        self._may_mark = may_mark
        self._marks: dict[str, _MarkSupport] = {}
        self._queues: WeakValueDictionary[CommandScope, asyncio.Lock] = (
            WeakValueDictionary()
        )

    @asynccontextmanager
    async def watch_marks(self, binding: ActiveBinding):
        """Subscribe to this connection’s shared probe only for eligible chats."""
        if not self._may_mark or not self._may_mark(binding):
            yield
            return
        support = self._marks[binding.token] = _MarkSupport()
        try:
            yield support.initial_answer
        finally:
            if self._marks.get(binding.token) is support:
                del self._marks[binding.token]

    def _chat_mark(self, binding: ActiveBinding) -> str | None:
        support = self._marks.get(binding.token)
        if not support or not support.offered or not self._may_mark or not self._may_mark(binding):
            return None
        incarnation = getattr(binding, "incarnation", None)
        session = getattr(binding, "session_id", None)
        epoch = getattr(binding, "binding_epoch", None)
        if not incarnation or not session or not is_integer(epoch, 1):
            return None
        return _fingerprint([binding.server_profile, binding.account_id, binding.member_id,
                             session, epoch, incarnation])

    def _forget_support(self, binding: ActiveBinding) -> None:
        if support := self._marks.get(binding.token):
            support.observe(False)

    async def send_direct(self, binding: ActiveBinding, path: str, body: dict) -> dict:
        """Send on the original direct route. Persist only the decision, never the text."""
        self._check_binding(binding)
        key = self._store.direct_key(binding.server_profile, binding.member_id, path, body["client_message_id"])
        proof = self._chat_mark(binding)
        # Only an identical request can reuse a decision after a lost reply.
        mark = _fingerprint([proof, body]) if proof else None
        marked, uncertain = self._store.claim_direct_send(key, mark, allow_new=getattr(binding, "own_chat", False))
        try:
            result = await self._request(
                "POST", path, binding.token, body={**body, "from_own_chat": True} if marked else body,
            )
        except ClientError as error:
            if not marked or not _mark_refused(error):
                raise
            self._forget_support(binding)
            self._store.claim_direct_send(key, None, allow_new=False)
            self._check_binding(binding)
            try:
                result = await self._request("POST", path, binding.token, body=body)
            except ClientError:
                if uncertain:
                    raise outcome_unknown() from None
                raise
        with suppress(sqlite3.Error):
            self._store.confirm_direct_send(key)
        return result

    @staticmethod
    def supports(method: str) -> bool:
        return method in KINDS

    def pending_message(self, binding: ActiveBinding, room_id: str) -> PendingMessage | None:
        """Return the pending message and a close operation limited to this attempt."""
        scope = CommandScope(binding.server_profile, binding.account_id, binding.member_id, room_id)
        pending = self._store.pending_command(scope)
        if not pending or not pending.request or pending.request["kind"] != "send_message":
            return None
        fields = {k: v for k, v in pending.request["parameters"].items()
                  if k not in ("membership_id", "expected_board_version")}

        async def close():
            # Let an in-flight send settle. Never block a receipt or a newer claim.
            async with self._queue_lock(scope):
                if self._store.pending_command(scope) == pending:
                    self._store.block_command(pending.operation_id, attempt=pending.attempts, redact=True)

        return PendingMessage(fields, close)


    def message_status(
        self, binding: ActiveBinding, room_id: str, client_message_id: str, *, operation_id: str | None = None
    ) -> dict:
        origin = _message_origin(binding)
        if origin is None:
            raise _no_message()
        scope = CommandScope(binding.server_profile, binding.account_id, binding.member_id, room_id.lower())
        keys: tuple[str, ...] = (_fingerprint(client_message_id),)
        if event := wake_event_from_key(client_message_id):
            keys += (_fingerprint(["wake_event_id", event]),)
        matches = [
            row for row, current in self._store.message_groups(actor=scope.actor, room_id=scope.room_id, keys=keys)
            if current and row["origin_binding"] == origin.binding and row["binding_epoch"] == origin.epoch
            and row["incarnation"] == origin.incarnation
        ]
        if len(matches) != 1 or (operation_id is not None and matches[0]["operation_id"] != operation_id):
            raise _no_message()
        return _message_status(matches[0], True)

    def owner_messages(
        self, profile: str, scopes: set[tuple[str, str]], *, binding: str | None = None,
        member_id: str | None = None, operation_ref: str | None = None,
    ) -> dict:
        if member_id is not None and not any(member == member_id for member, _ in scopes):
            raise _no_message()
        entries = []
        for row, current in self._store.message_groups(reference=operation_ref):
            server, account, member = json.loads(row["actor"])
            if server != profile or (member, account) not in scopes:
                continue
            if operation_ref is not None:
                if current and row["operation_ref"] == UUID(operation_ref).hex:
                    return _message_status(row, True)
                continue
            known = row["origin_binding"] is not None
            if binding is not None:
                if row["origin_binding"] != binding:
                    continue
            elif known or member != member_id:
                continue
            result = _message_status(row, current)
            if current and not (
                result["holds_slot"] or result["can_retry"] or result["reason"] == "legacy_unclassified"
            ):
                continue
            entries.append({
                **result, "room_id": row["room_id"], "member_id": member,
                "binding_epoch": row["binding_epoch"], "created_at": row["created_at"],
                "origin_known": known,
            })
        if operation_ref is not None:
            raise _no_message()
        return {"messages": entries}

    def invalidate_member(
        self, server_profile: str, account_id: str, member_id: str
    ) -> None:
        self._store.invalidate_commands(server_profile, account_id, member_id)

    def invalidate_room(
        self,
        server_profile: str,
        account_id: str,
        member_id: str,
        room_id: str,
        *,
        membership_id: str | None = None,
    ) -> None:
        self._store.invalidate_commands(
            server_profile,
            account_id,
            member_id,
            room_id=room_id,
            membership_id=membership_id,
            reason="membership_changed" if membership_id else "access_lost",
        )

    def _queue_lock(self, scope: CommandScope) -> asyncio.Lock:
        lock = self._queues.get(scope)
        if lock is None:
            lock = self._queues[scope] = asyncio.Lock()
        return lock

    async def worker_answer(self, profile, account, member, room, key, *, give_up=False):
        """Inspect or retire one worker message, serialized with submission and reconnect."""
        scope = CommandScope(profile, account, member, room)
        event = wake_event_from_key(key)
        retry_key = _fingerprint(["wake_event_id", event] if event else key)
        async with self._queue_lock(scope):
            return self._store.worker_answer(scope, retry_key, give_up=give_up)

    async def execute(self, binding: ActiveBinding, method: str, params: dict) -> dict | None:
        try:
            return await self._execute(binding, method, params)
        except ClientError as error:
            if not self._binding_current(binding) and (
                error.disposition is None or error.disposition["reason"] == "access_lost"
            ):
                # A reconnect alone does not end a pending operation.
                # A revoked caller gets only the historical in-flight result,
                # never the current disposition or recovery instructions.
                if error.code == "command_result_unavailable":
                    raise ClientError(error.code, "The command committed but its result is unavailable") from None
                if error.code == "command_outcome_unknown":
                    raise ClientError(error.code, "The room command outcome is unknown") from None
                error.disposition = None
            elif error.disposition is None:
                _describe(error)
            elif (method == "ack_board" and error.code == "command_result_unavailable"
                  and error.disposition["state"] == "confirmed"
                  and error.disposition["reason"] != "confirmed"):
                raise ClientError(error.code, "The previous acknowledgement no longer applies. Read the Board and acknowledge it again.",
                                  reason=error.reason, disposition=error.disposition) from None
            elif (method == "ack_board" and error.code == "command_outcome_unknown"
                  and error.disposition["state"] == "unknown" and not error.disposition["can_retry"]):
                raise ClientError(error.code, "The acknowledgement outcome is unknown. Read the Board and acknowledge it again.",
                                  reason=error.reason, disposition=error.disposition) from None
            raise

    async def _execute(
        self, binding: ActiveBinding, method: str, params: dict
    ) -> dict | None:
        kind = KINDS.get(method)
        if kind is None and method == "join_room" and (
            "invitation_id" in params or "invitation_token" in params
        ):
            kind = "accept_invitation"
        if kind is None:
            return None
        room_id = params.get("room_id", "").lower()
        scope = CommandScope(
            binding.server_profile, binding.account_id, binding.member_id, room_id
        )
        fields = _intent_parameters(kind, params)
        retry_field = RETRY_KEYS.get(kind)
        caller_key = fields[retry_field] if retry_field is not None else None
        ephemeral_token: str | None = None
        if kind in {"join_room", "accept_invitation"}:
            raw_token = fields.pop("invitation_token", None)
            if isinstance(raw_token, str):
                ephemeral_token = raw_token
        if kind in {"join_room", "accept_invitation", "leave_room"}:
            caller_key = fields.pop("client_request_id", None)
        retry_key: str | None
        if kind == "send_message" and "wake_event_id" in fields:
            event_id = fields["wake_event_id"]
            if not is_integer(event_id, 1) or wake_event_from_key(caller_key) != event_id:
                raise ClientError("invalid_request", "wake_event_id must match the wake reply key")
            # Preserve historical outbox receipts indexed solely by the public key.
            retry_key = _fingerprint(["wake_event_id", fields["wake_event_id"]])
        else:
            retry_key = _fingerprint(caller_key) if caller_key is not None else None
        intent = _fingerprint([room_id, fields])
        async with self._queue_lock(scope):
            return await self._submit(
                binding, scope, kind, fields, intent, retry_key, ephemeral_token=ephemeral_token
            )

    async def retry_pending(self, binding: ActiveBinding) -> None:
        """On reconnection, send each eligible durable intent at most once automatically."""
        actor = CommandScope(
            binding.server_profile, binding.account_id, binding.member_id, ""
        )
        queue = self._store.reconnect_queue(actor, RECONNECT_LIMIT)
        if not queue:
            return
        try:
            generation, supported, task_outcomes, hidden_rooms = await self._capabilities(binding)
        except ClientError:
            for _, operation_id in queue:
                current = self._store.command_by_id(operation_id)
                if current:
                    self._store.defer_command(current)
            return
        for room_id, operation_id in queue:
            if not self._binding_current(binding):
                return
            scope = replace(actor, room_id=room_id)
            async with self._queue_lock(scope):
                command = self._store.pending_command(scope)
                if (
                    command is None
                    or command.request is None
                    or command.attempts
                    or command.operation_id != operation_id
                ):
                    continue
                kind = command.request["kind"]
                if _creates_hidden(command) and not hidden_rooms:
                    # The queue holds only commands that were never sent (attempts = 0), and
                    # the Server offers no hidden rooms now: end it. One that was sent is
                    # settled when it is asked for again, or by the next ordinary creation.
                    self._refuse_unsent(command, _hidden_rooms.unsupported())
                    continue
                if generation is not None and generation != command.generation:
                    self._store.block_command(operation_id, redact=True, reason="server_restored")
                    continue
                if generation is None or kind not in supported:
                    self._store.block_command(operation_id, redact=True, reason="capability_lost")
                    continue
                if (
                    kind == "finish_task"
                    and not task_outcomes
                    and any(key in command.request["parameters"] for key in FINISH_FIELDS)
                ):
                    # The Server no longer records outcomes: end the close, never send it.
                    self._refuse_stored_close(command)
                    continue
                try:
                    membership = (
                        await self._membership(binding, room_id, generation)
                        if room_id
                        else Membership(None, 0)
                    )
                    if not self._still_eligible(command, kind, membership):
                        self._store.block_command(operation_id, redact=True, reason="membership_changed")
                        continue
                    if kind in BOARD_KINDS:
                        meta = await self._room_metadata(binding, room_id, membership)
                        if self._check_board(command, meta):
                            continue
                except ClientError as exc:
                    self._read_failure(command, exc)
                    continue
                try:
                    await self._dispatch(binding, command, automatic=True)
                except ClientError as exc:
                    if exc.code in {
                        "unavailable",
                        "member_identity_changed",
                        "server_generation_changed",
                    }:
                        return

    async def _submit(
        self,
        binding: ActiveBinding,
        scope: CommandScope,
        kind: str,
        fields: dict,
        intent: str,
        retry_key: str | None,
        *,
        ephemeral_token: str | None = None,
    ) -> dict | None:
        self._check_result_binding(binding, scope, kind, fields, retry_key, intent)
        retry_key, command = self._stored_command(scope, kind, fields, retry_key, intent)
        if command is not None:
            if command.intent != intent:
                raise ClientError(
                    "conflict",
                    "The room command retry key refers to a different request",
                )
            if command.blocked and not command.board_recovery:
                raise self._current_failure(command)
        draft = None if command else self._store.reviewable_draft(scope, kind, retry_key, intent)
        if draft and (draft.room_id != scope.room_id or draft.intent != intent):
            # Only a reviewable draft may move to a fresh Board version.
            # Compare every other field, including task and wake preconditions.
            if draft.room_id != scope.room_id or kind not in BOARD_KINDS or not draft.request:
                raise ClientError("conflict", "This key belongs to another request.")
            original = draft.request["parameters"].copy()
            original.pop("expected_board_version", None)
            proposed = {**fields, "membership_id": draft.membership_id}
            proposed.pop("expected_board_version", None)
            if _fingerprint(original) != _fingerprint(proposed):
                raise ClientError("conflict", "This key belongs to another request.")
        pending = self._store.pending_command(scope)
        try:
            generation, commands, task_outcomes, hidden_rooms = await self._capabilities(binding)
        except ClientError as exc:
            if command is not None:
                raise self._read_failure(command, exc) from None
            raise
        if draft and (generation != draft.generation or kind not in commands):
            reason = "server_restored" if generation and generation != draft.generation else "capability_lost"
            self._store.block_command(draft.operation_id, redact=True, reason=reason)
            raise self._current_failure(draft)
        if command and generation is not None and command.generation != generation:
            self._store.block_command(command.operation_id, redact=True, reason="server_restored")
            raise self._current_failure(command)
        unoffered = "visible_to" in fields and not hidden_rooms
        if unoffered and (command is None or not command.attempts):
            # Never without the field either: that would create an ordinary room.
            if command is not None:
                raise self._refuse_unsent(command, _hidden_rooms.unsupported())
            raise _hidden_rooms.unsupported()
        if (
            kind == "finish_task"
            and not task_outcomes
            and any(key in fields for key in FINISH_FIELDS)
        ):
            # Never fall back to a plain finish: that would turn a close as stale
            # into what reads as a completion.
            if command is not None:
                raise self._refuse_stored_close(command)
            raise _outcomes_unsupported()
        if kind not in commands or generation is None:
            if command is not None:
                self._store.block_command(command.operation_id, redact=True, reason="capability_lost")
                raise self._current_failure(command)
            if pending is not None:
                raise _pending()
            return None
        membership = Membership(None, 0)
        claimed = False
        if scope.room_id:
            try:
                membership = await self._membership(binding, scope.room_id, generation)
            except ClientError as exc:
                if exc.code in {"room_archived", "not_found"}:
                    self.invalidate_room(
                        scope.server_profile,
                        scope.account_id,
                        scope.member_id,
                        scope.room_id,
                    )
                if command is not None:
                    raise self._read_failure(command, exc) from None
                if kind == "leave_room" and exc.code == "not_found":
                    return self._leave_without_membership(
                        scope, generation, fields, retry_key, intent
                    )
                raise
        if draft and draft.membership_id != membership.identifier:
            self._store.block_command(draft.operation_id, redact=True, reason="membership_changed")
            raise self._current_failure(draft)
        board_verified = False
        if command is not None:
            if not self._still_eligible(command, kind, membership):
                self._store.block_command(command.operation_id, redact=True, reason="membership_changed")
                raise self._current_failure(command)
            if kind in BOARD_KINDS and command.request is not None:
                try:
                    meta = await self._room_metadata(binding, scope.room_id, membership)
                except ClientError as exc:
                    raise self._read_failure(command, exc) from None
                if self._check_board(command, meta):
                    if not command.attempts:
                        raise self._current_failure(command)
                    current = self._store.command_by_id(command.operation_id)
                    if current is None or not current.board_recovery:
                        raise self._current_failure(command)
                    command = current
                    board_verified = (is_integer(meta.get("acked_board_version"), 1)
                                      and meta["acked_board_version"] == meta["current_board_version"])
                if command.board_recovery and not board_verified:
                    raise self._current_failure(command)
        else:
            if kind == "leave_room" and membership.identifier is None:
                return self._leave_without_membership(
                    scope, generation, fields, retry_key, intent
                )
            metadata = (
                await self._room_metadata(binding, scope.room_id, membership)
                if membership.identifier
                else {}
            )
            if pending is not None:
                if pending.generation != generation:
                    self._store.block_command(pending.operation_id, redact=True, reason="server_restored")
                elif pending.request and pending.request["kind"] not in commands:
                    self._store.block_command(pending.operation_id, redact=True, reason="capability_lost")
                elif _creates_hidden(pending) and not hidden_rooms:
                    # If it stays pending, ``stage_command`` below refuses the caller's
                    # command (one pending command in a queue) and nothing of it is sent.
                    await self._settle_hidden_creation(binding, pending)
                else:
                    self._check_queue(pending, membership, metadata)
            if draft and kind in BOARD_KINDS:
                current_version = metadata.get("current_board_version")
                ack = metadata.get("acked_board_version")
                stale_version = (
                    draft.request["parameters"].get("expected_board_version")
                    if draft.reason == "stale_board_version" and draft.request else None
                )
                if (
                    ack is None or not is_integer(ack, 1) or ack != current_version
                    or fields.get("expected_board_version", current_version) != current_version
                    or (draft.reason == "stale_board_version" and (
                        stale_version is None or not is_integer(stale_version, 1) or ack <= stale_version
                    ))
                ):
                    raise _describe(ClientError(
                        "board_ack_required", "Read and acknowledge the current Board before resubmitting."
                    ), draft)
            parameters = self._capture(kind, fields, membership, metadata)
            body = {
                "operation_id": str(uuid4()),
                "expected_member_id": binding.member_id,
                "server_generation": generation,
                "kind": kind,
                **({"room_id": scope.room_id} if scope.room_id else {}),
                "parameters": parameters,
            }
            self._check_binding(binding)
            command = self._store.stage_command(
                scope, generation, membership.identifier, retry_key, intent, body,
                dispatching=True, predecessor=draft.operation_id if draft else None,
                origin=_message_origin(binding) if kind == "send_message" else None,
                chat_mark=self._chat_mark(binding) if kind == "send_message" and getattr(binding, "own_chat", False) else None,
            )
            claimed = True
            if command is None:
                winner = self._store.find_command(scope, kind, retry_key, intent)
                if winner is not None:
                    if winner.intent != intent:
                        raise ClientError("conflict", "This key belongs to another request.")
                    raise self._current_failure(winner)
                raise _pending()
        receipt = command.receipt
        if receipt is None:
            try:
                receipt = await self._dispatch(
                    binding, command, ephemeral_token=ephemeral_token, claimed=claimed,
                    unoffered=unoffered, board_verified=board_verified,
                )
            except ClientError as error:
                current = self._store.command_by_id(command.operation_id)
                if current is not None and self._binding_current(binding):
                    if current.receipt is not None:
                        # Preserve the historical error code for a stale creation
                        # refusal while reporting what the winning receipt proves.
                        raise _describe(ClientError(error.code, "Committed. Do not resend."), current) from None
                    _describe(error, current)
                raise
        self._check_result_binding(binding, scope, kind, fields, retry_key, intent)
        if not self._store.command_result_current(command.operation_id):
            raise self._current_failure(command)
        try:
            result = await self._hydrate(
                binding, generation, command, kind, fields, receipt
            )
        except ClientError as exc:
            if exc.code in ACCESS_LOST:
                self._store.block_command(command.operation_id, redact=True, reason=_reason(exc.code))
            raise self._current_failure(command) from None
        self._check_result_binding(binding, scope, kind, fields, retry_key, intent)
        if not self._store.release_command_result(command.operation_id):
            raise _result_unavailable()
        return result

    def _check_binding(self, binding: ActiveBinding) -> None:
        if not self._binding_current(binding):
            raise ClientError("not_found", "Local session is unavailable")

    def _stored_command(
        self,
        scope: CommandScope,
        kind: str,
        fields: dict,
        retry_key: str | None,
        intent: str,
    ) -> tuple[str | None, StoredCommand | None]:
        """The command this request is about, under the key it is stored with."""
        command = self._store.find_command(scope, kind, retry_key, intent)
        if (
            command is not None and command.intent != intent and command.receipt is not None
            and not command.blocked and kind == "send_message" and "wake_event_id" not in fields
            and wake_event_from_key(fields["client_message_id"]) is not None
        ):
            # An ordinary pre-upgrade post and its later wake reply can share a key.
            # Let the Server resolve each distinct unmarked payload, then retain its receipt.
            retry_key = _fingerprint(["unmarked_wake", intent])
            command = self._store.find_command(scope, kind, retry_key, intent)
        return retry_key, command

    def _check_result_binding(
        self,
        binding: ActiveBinding,
        scope: CommandScope,
        kind: str,
        fields: dict,
        retry_key: str | None,
        intent: str,
    ) -> None:
        """Answer a caller whose binding is gone by what the Client knows of its command.

        The result itself stays hidden. Only a command of this session that the Client
        stored with the Server's receipt for this very request is answered
        `command_result_unavailable`, so that the caller does not take a committed command
        for one that never happened and send it again. Any other command stays
        `not_found`: one the Client never saw, another agent's included, one it stored
        without a receipt, one under the same retry key for a different request, one the
        Server rejected and one without a retry key whose result was already returned.
        """
        if self._binding_current(binding):
            return
        if kind == "acknowledge_board":
            command = self._store.find_command(scope, kind, retry_key, intent, include_closed=True)
        else:
            _, command = self._stored_command(scope, kind, fields, retry_key, intent)
        if command is not None and command.intent == intent and command.receipt is not None:
            raise _result_unavailable()
        raise ClientError("not_found", "Local session is unavailable")

    async def _read(
        self, binding: ActiveBinding, path: str, query: dict | None = None
    ) -> dict:
        self._check_binding(binding)
        result = await self._request("GET", path, binding.token, query=query)
        self._check_binding(binding)
        return result

    async def _capabilities(self, binding: ActiveBinding) -> tuple[str | None, list, bool, bool]:
        support = self._marks.get(binding.token)
        version = support.version if support else None
        try:
            result = await self._read(binding, "/sync/capabilities")
        except ClientError as exc:
            if exc.code != "not_found":
                raise
            self._check_binding(binding)
            if support and version == support.version:
                support.observe(False)
            return None, [], False, False
        generation = result.get("server_generation")
        commands = result.get("commands", [])
        if (
            not is_integer(result.get("version"), 1, 1)
            or not isinstance(generation, str)
            or not is_string(generation, 1024)
            or not isinstance(commands, list)
            or not all(is_string(kind, 64) for kind in commands)
        ):
            raise unavailable()
        if support and version == support.version:
            support.observe(result.get("message_chat_marks") is True)
        return (
            generation, commands, result.get("task_outcomes") is True, _hidden_rooms.offered(result)
        )

    async def _membership(
        self, binding: ActiveBinding, room_id: str, generation: str
    ) -> Membership:
        result = await self._read(
            binding,
            f"/rooms/{room_id}/membership-state",
            {"expected_member_id": binding.member_id},
        )
        if result.get("server_generation") != generation:
            raise ClientError(
                "server_generation_changed", "The Server generation changed"
            )
        if result.get("member_id") != binding.member_id:
            raise ClientError(
                "member_identity_changed", "The registered member changed"
            )
        membership = result.get("membership_id")
        revision = result.get("membership_revision")
        if (
            result.get("room_id") != room_id
            or "membership_id" not in result
            or (membership is not None and not is_string(membership, 128))
            or type(revision) is not int
            or revision < 0
        ):
            raise unavailable()
        return Membership(membership, revision)

    async def _room_metadata(
        self, binding: ActiveBinding, room_id: str, membership: Membership
    ) -> dict:
        listing = await self._read(binding, "/rooms", {"include_membership": "true"})
        rooms = listing.get("rooms")
        if not isinstance(rooms, list):
            raise unavailable()
        for room in rooms:
            if isinstance(room, dict) and room.get("room_id") == room_id:
                if room.get("membership_id") != membership.identifier:
                    raise ClientError(
                        "membership_changed", "The room membership changed"
                    )
                return room
        raise ClientError("membership_changed", "The room membership changed")

    @staticmethod
    def _still_eligible(
        command: StoredCommand, kind: str, membership: Membership
    ) -> bool:
        if command.receipt is not None and kind in {"join_room", "accept_invitation"}:
            return membership.identifier == command.receipt.get("membership_id")
        if kind in {"join_room", "accept_invitation"}:
            expected_revision = (
                command.request["parameters"]["membership_revision"]
                if command.request
                else -1
            )
            if (
                command.attempts
                and command.membership_id is None
                and membership.identifier
                and membership.revision == expected_revision + 1
            ):
                return True  # An exact receipt may confirm the join.
            return (
                membership.revision == expected_revision
                and membership.identifier == command.membership_id
            )
        if kind == "leave_room" and command.attempts and membership.identifier is None:
            return True  # An exact leave receipt can be recovered with no membership.
        return membership.identifier == command.membership_id

    def _check_queue(
        self, pending: StoredCommand, membership: Membership, metadata: dict
    ) -> None:
        if pending.request is None:
            raise _pending()
        kind = pending.request["kind"]
        if not self._still_eligible(pending, kind, membership):
            self._store.block_command(pending.operation_id, redact=True, reason="membership_changed")
            return
        if kind in BOARD_KINDS and self._check_board(pending, metadata, competing=True):
            return
        parameters = pending.request["parameters"]
        version = parameters.get("version")
        if version is not None and metadata.get("current_board_version") != version:
            self._store.block_command(pending.operation_id, reason="stale_board_version", redact=True)
            return
        raise _pending()

    _capture = staticmethod(capture_context)

    def _refuse_stored_close(self, command: StoredCommand) -> ClientError:
        """End a stored finish that the Server can no longer record, without sending it.

        A close that was never dispatched is recorded as refused, so the room's queue
        moves on and the same request can start afresh once the Server records
        outcomes. One that was dispatched may have committed: it is blocked, and its
        caller is told the outcome is unknown. So is the caller that loses the claim
        to another Client process, which may be sending the command: this process
        then writes nothing and leaves the command to the one that holds it.
        """
        if command.attempts:
            self._store.block_command(command.operation_id, reason="capability_lost", redact=True)
            return self._current_failure(command)
        return self._refuse_unsent(command, _outcomes_unsupported())

    def _refuse_unsent(self, command: StoredCommand, refusal: ClientError) -> ClientError:
        # A concurrent Client can take the command before the claim or
        # between claim and refusal. In either case report the winner.
        if not self._store.mark_command_dispatch(command) or not self._store.reject_command(
            command.operation_id, "unsupported_capability", reason="capability_lost"
        ):
            return self._current_failure(command)
        return _describe(refusal, self._store.command_by_id(command.operation_id))

    async def _settle_hidden_creation(self, binding: ActiveBinding, pending: StoredCommand) -> None:
        """End a stored hidden-room creation so that another creation can follow.

        The Server offers no hidden rooms now. One that was never sent is refused. One that
        was sent is repeated: the Server answers with its receipt or refuses it. Without a
        clear answer it stays pending, and so does the caller's.
        """
        if not pending.attempts:
            self._refuse_unsent(pending, _hidden_rooms.unsupported())
            return
        with suppress(ClientError):
            await self._dispatch(binding, pending, unoffered=True)

    def _check_board(self, command: StoredCommand, metadata: dict, *, competing: bool = False) -> bool:
        assert command.request is not None
        observed = metadata.get("current_board_version")
        expected = command.request["parameters"].get("expected_board_version")
        if not is_integer(observed, 1) or not is_integer(expected, 1) or observed < expected:
            if competing:
                # An unreadable precondition cannot release another command's
                # reservation or describe its delivery to the waiting caller.
                raise _pending()
            raise self._read_failure(command, unavailable())
        if observed == expected:
            return False
        self._store.board_changed(command.operation_id)
        return True

    def _current_failure(self, command: StoredCommand) -> ClientError:
        current = self._store.command_by_id(command.operation_id) or command
        if current.state in {"never_sent", "temporary"}:
            return _describe(ClientError("unavailable", "Retry the same request later."), current)
        if current.state == "refused" and current.reason in REVIEWABLE_REJECTIONS and not current.blocked:
            return _describe(ClientError(current.reason, "Read and acknowledge the current Board before resubmitting."), current)
        return _describe(_blocked(current), current)

    def _read_failure(self, command: StoredCommand, failure: ClientError) -> ClientError:
        if command.receipt:
            return _describe(_result_unavailable(), command)
        if failure.code in {"room_archived", "membership_changed", "member_identity_changed", "member_retired", "not_found"}:
            reason = "membership_changed" if failure.code == "membership_changed" else "access_lost"
            self._store.block_command(command.operation_id, redact=True, reason=reason)
        elif not command.attempts:
            self._store.defer_command(command)
            current = self._store.command_by_id(command.operation_id)
            if current and current.state == "temporary":
                return _describe(ClientError("unavailable", "Room check temporarily unavailable. Retry the same request later."), current)
        return self._current_failure(command)

    def _stale_refusal(self, binding: ActiveBinding, command: StoredCommand) -> ClientError:
        """The conditional refusal lost to another claim, receipt or access change."""
        if not self._binding_current(binding):
            current = self._store.command_by_id(command.operation_id)
            if current and current.receipt is not None:
                return _result_unavailable()
            if current and current.blocked and not current.board_recovery:
                return ClientError("not_found", "Unknown or unapproved session")
        return ClientError(
            "command_outcome_unknown",
            "The room command outcome is unknown. Do not post again. Recover only the exact original request.",
        )

    async def _dispatch(
        self,
        binding: ActiveBinding,
        command: StoredCommand,
        *,
        automatic: bool = False,
        ephemeral_token: str | None = None,
        claimed: bool = False,
        unoffered: bool = False,
        board_verified: bool = False,
        fallback: bool = False,
    ) -> dict:
        """Send one command. ``unoffered``: a repeated hidden-room creation on a Server that
        offers no hidden rooms now. It looks for the receipt first, so its refusal of the
        request says that the room was never created."""
        self._check_binding(binding)
        # The first claim was made atomically with staging. Later claims check
        # the stored mark and its counter in the same write as the claim.
        mark = command.chat_mark
        if mark and not claimed and self._chat_mark(binding) != mark:
            mark = None
        if command.request is None or not (
            claimed or self._store.mark_command_dispatch(
                command, automatic=automatic, recover=board_verified, chat_mark=mark,
            )
        ):
            raise self._current_failure(command)
        body = command.request
        if mark:
            body = {**body, "parameters": {**body["parameters"], "from_own_chat": True}}
        if ephemeral_token is not None and body.get("kind") in {"join_room", "accept_invitation"}:
            body = {
                **body,
                "parameters": {**body["parameters"], "invitation_token": ephemeral_token},
            }
        try:
            result = await self._request(
                "POST", "/room-commands", binding.token, body=body
            )
        except OSError:
            raise self._current_failure(command) from None
        except ClientError as exc:
            if mark and _mark_refused(exc):
                self._forget_support(binding)
                # The refusal proves only this attempt did not commit. A
                # competing claim, receipt or stop prevents the new dispatch.
                retry = replace(command, attempts=command.attempts + 1, chat_mark=None)
                if not self._store.clear_command_mark(retry):
                    raise self._current_failure(command) from None
                return await self._dispatch(binding, retry, fallback=True)
            if exc.code == "not_sent":
                if self._store.rollback_command_dispatch(command.operation_id):
                    raise _command_not_sent() from None
                raise self._current_failure(command) from None
            if exc.code in NATIVE_OTHER:
                if _reason(exc.code) == "access_lost":
                    self._store.block_command(
                        command.operation_id, reason="access_lost", redact=True, attempt=command.attempts + 1
                    )
                raise self._current_failure(command) from None
            if exc.code not in (REVIEWABLE_REJECTIONS | TEMPORARY_AFTER_DISPATCH | INVALIDATING | REFUSED_FOR_GOOD):
                # A transport failure or an unrecognized reply proves no refusal.
                raise self._current_failure(command) from None
            if unoffered and exc.code == "invalid_request":
                if self._store.reject_command(
                    command.operation_id, "unsupported_capability", attempt=command.attempts + 1
                ):
                    raise _hidden_rooms.not_created() from None
                raise self._stale_refusal(binding, command) from None
            attempt = command.attempts + 1
            # The transport accepts this reason only on a 409. After any
            # uncertainty we also need the verified exact Board recovery.
            stale_board = (
                body["kind"] in BOARD_KINDS
                and exc.code == "conflict"
                and exc.reason == "stale_board_version"
            )
            proof = board_verified and stale_board
            # The fallback follows exactly one proven rejection. Every
            # earlier attempt still counts towards an uncertain outcome.
            if command.attempts > int(fallback) and not proof:
                if (
                    stale_board
                    or (exc.code in REVIEWABLE_REJECTIONS and body["kind"] in BOARD_KINDS)
                    or (command.board_recovery and exc.code == "conflict")
                ):
                    self._store.board_changed(command.operation_id, attempt=attempt)
                elif unoffered or exc.code not in TEMPORARY_AFTER_DISPATCH:
                    self._store.block_command(command.operation_id, reason=_reason(exc.code), redact=True, attempt=attempt)
                raise self._current_failure(command) from None
            if not self._store.reject_command(
                command.operation_id,
                exc.code, attempt=attempt, board_proof=proof,
                reason="stale_board_version" if stale_board else _reason(exc.code),
                keep_draft=stale_board or exc.code in REVIEWABLE_REJECTIONS | TEMPORARY_AFTER_DISPATCH,
            ):
                raise self._stale_refusal(binding, command) from None
            if stale_board:
                raise ClientError(
                    "conflict", "The earlier operation did not commit. Resubmit the same request after Board review.",
                    reason="stale_board_version",
                ) from None
            raise
        receipt = self._validate_receipt(command, command.request, result) if isinstance(result, dict) else None
        if receipt is None:
            raise self._current_failure(command)
        self._store.save_command_receipt(command.operation_id, receipt)
        if command.request["kind"] == "leave_room":
            self._store.invalidate_commands(
                binding.server_profile,
                binding.account_id,
                binding.member_id,
                room_id=command.room_id,
                membership_id=command.membership_id,
                keep_self_leave=True,
                reason="left_room",
            )
        return receipt

    @staticmethod
    def _validate_receipt(
        command: StoredCommand, request: dict, result: dict
    ) -> dict | None:
        kind = request["kind"]
        parameters = request["parameters"]
        receipt = result.get("receipt")
        if (
            result.get("operation_id") != command.operation_id
            or result.get("server_generation") != command.generation
            or not isinstance(receipt, dict)
            or receipt.get("kind") != kind
            or not is_uuid(receipt.get("room_id"))
            or (command.room_id and receipt["room_id"] != command.room_id)
        ):
            return None
        validators = {
            "room_id": is_uuid,
            "membership_id": lambda value: is_string(value, 128),
            "member_id": is_uuid,
            "version": lambda value: is_integer(value, 1),
            "message_id": lambda value: is_integer(value, 1, (1 << 63) - 1),
            "task_id": is_uuid,
            "departure_event_id": lambda value: (
                value is None or is_integer(value, 1, (1 << 63) - 1)
            ),
            "leader_member_id": lambda value: value is None or is_uuid(value),
            "leadership_epoch": lambda value: is_integer(value, 1),
            "pending": lambda value: type(value) is bool,
            "left": lambda value: type(value) is bool,
            "invitation_id": is_uuid,
            "expires_at": lambda value: is_string(value, 64),
            "status": lambda value: is_string(value, 32),
            "dm_id": is_uuid,
            "created_at": lambda value: is_string(value, 64),
            "invitee_member_id": is_uuid,
            "issuer_member_id": is_uuid,
            "has_token": lambda value: type(value) is bool,
        }
        allowed = RECEIPT_FIELDS.get(kind, set())
        if any(
            key != "kind" and key not in allowed
            for key in receipt
        ):
            return None
        if any(
            key not in validators or not validators[key](value)
            for key, value in receipt.items()
            if key != "kind"
        ):
            return None
        if kind == "send_message" and "message_id" not in receipt:
            return None
        if kind in TASKS and (
            "task_id" not in receipt
            or receipt["task_id"] != parameters.get("task_id", receipt["task_id"])
        ):
            return None
        if kind in {"create_room", "join_room", "accept_invitation"} and "membership_id" not in receipt:
            return None
        if kind == "invite" and (
            "invitation_id" not in receipt
            or "message_id" not in receipt
            or "dm_id" not in receipt
            or "expires_at" not in receipt
            or "status" not in receipt
        ):
            return None
        if kind == "revoke_invitation" and "invitation_id" not in receipt:
            return None
        if kind == "handoff_leadership" and "leadership_epoch" not in receipt:
            return None
        if (
            kind == "remove_member"
            and receipt.get("member_id") != parameters["target_member_id"]
        ):
            return None
        if kind in {"publish_board", "acknowledge_board"} and receipt.get(
            "version"
        ) != parameters["version"] + (kind == "publish_board"):
            return None
        return receipt

    @staticmethod
    def _leave_result(room_id: str, fields: dict, receipt: dict) -> dict:
        result: dict = {"room_id": room_id}
        if fields.get("notify"):
            result["departure_event_id"] = receipt.get("departure_event_id")
        return result

    def _leave_without_membership(
        self,
        scope: CommandScope,
        generation: str,
        fields: dict,
        retry_key: str | None,
        intent: str,
    ) -> dict:
        if retry_key is None:
            return self._leave_result(scope.room_id, fields, {})
        # Remember this explicit intent without referring it to a future membership.
        body = {
            "operation_id": str(uuid4()),
            "expected_member_id": scope.member_id,
            "server_generation": generation,
            "kind": "leave_room",
            "room_id": scope.room_id,
            "parameters": fields,
        }
        command = self._store.stage_command(
            scope, generation, None, retry_key, intent, body, blocked=True
        )
        if command is None:
            raise _pending()
        raise self._current_failure(command)

    @staticmethod
    def _invitation_fields(receipt: dict) -> dict:
        return {
            key: receipt[key]
            for key in (
                "room_id",
                "invitation_id",
                "message_id",
                "dm_id",
                "expires_at",
                "status",
            )
        }

    async def _invite_result(self, binding: ActiveBinding, receipt: dict) -> dict:
        """Rebuild the invite result from the inviter's own DM, never the journal."""
        message_id = receipt["message_id"]
        dm_id = receipt["dm_id"]
        try:
            page = await self._read(
                binding,
                f"/dms/{dm_id}/messages",
                {"after": message_id - 1, "limit": 1},
            )
        except ClientError as exc:
            if exc.code != "not_found":
                raise
            return self._invitation_fields(receipt)
        rows = page.get("messages")
        if not isinstance(rows, list):
            raise unavailable()
        if not rows or not isinstance(rows[0], dict):
            return self._invitation_fields(receipt)
        message = rows[0]
        if message.get("message_id") != message_id:
            # The invitation message was purged; the invite itself still happened.
            return self._invitation_fields(receipt)
        if (
            message.get("dm_id") != dm_id
            or message.get("sender_member_id") != binding.member_id
            or not is_string(message.get("client_message_id"), 128)
            or not is_string(message.get("text"), 8_000)
            or not (
                message.get("created_at") is None
                or is_string(message.get("created_at"), 64)
            )
        ):
            raise unavailable()
        return {
            "message_id": message_id,
            "dm_id": dm_id,
            "sender_member_id": message["sender_member_id"],
            "client_message_id": message["client_message_id"],
            "text": message["text"],
            "created_at": message["created_at"],
            "invitation_id": receipt["invitation_id"],
            "expires_at": receipt["expires_at"],
            "status": receipt["status"],
        }

    async def _hydrate(
        self,
        binding: ActiveBinding,
        generation: str,
        command: StoredCommand,
        kind: str,
        fields: dict,
        receipt: dict,
    ) -> dict:
        room_id = receipt["room_id"]
        path = f"/rooms/{room_id}"
        if kind == "leave_room":
            return self._leave_result(room_id, fields, receipt)
        if kind == "invite":
            return await self._invite_result(binding, receipt)
        if kind in {"handoff_leadership", "revoke_invitation"}:
            return {key: value for key, value in receipt.items() if key != "kind"}
        if kind == "confirm_room_leadership":
            return {key: value for key, value in receipt.items() if key != "kind"}
        if kind == "remove_member":
            if command.receipt is not None:
                membership = await self._membership(binding, room_id, generation)
                metadata = await self._room_metadata(binding, room_id, membership)
                if (
                    membership.identifier != command.membership_id
                    or metadata.get("can_remove_members") is not True
                ):
                    raise ClientError(
                        "forbidden", "The acting member has no room leadership"
                    )
            return {
                "room_id": room_id,
                "member_id": receipt["member_id"],
                "departure_event_id": receipt.get("departure_event_id"),
            }
        if kind == "acknowledge_board":
            return {"version": receipt["version"]}
        expected_membership: str | None = command.membership_id
        if kind in {"create_room", "join_room", "accept_invitation"}:
            expected_membership = receipt["membership_id"]
            result = await self._read(binding, path)
            keys = ["room_id", "name"]
            if kind == "create_room":
                keys.append("history_policy")
            if any(key not in result for key in keys):
                raise unavailable()
            # A hidden room says so, and who can see it (room-visibility.md#operations).
            keys += [key for key in ("visible_to_enabled", "visible_to") if key in result]
            result = {key: result[key] for key in keys}
        elif kind == "send_message":
            message_id = receipt["message_id"]
            history = await self._read(
                binding,
                f"{path}/messages",
                {
                    "membership_id": expected_membership,
                    "after": message_id - 1,
                    "limit": 1,
                },
            )
            rows = history.get("messages")
            if (
                not isinstance(rows, list)
                or len(rows) != 1
                or not isinstance(rows[0], dict)
                or rows[0].get("message_id") != message_id
                or rows[0].get("sender_member_id") != binding.member_id
                or rows[0].get("client_message_id") != fields["client_message_id"]
            ):
                raise unavailable()
            result = rows[0]
        elif kind in TASKS:
            task_id = receipt["task_id"]
            result = await self._read(binding, f"{path}/tasks/{task_id}")
            if result.get("task_id") != task_id:
                raise unavailable()
        else:
            result = await self._read(binding, f"{path}/board/view")
            if (
                result.get("version") != receipt["version"]
                or result.get("can_edit") is not True
            ):
                raise unavailable()
        membership = await self._membership(binding, room_id, generation)
        if (
            membership.identifier != expected_membership
            or result.get("room_id") != room_id
        ):
            raise ClientError("membership_changed", "The room membership changed")
        return result
