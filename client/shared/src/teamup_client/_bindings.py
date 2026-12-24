"""Binding authentication, session-member binding establishment, and wake leases.

This module owns session authentication, account ownership verification,
swappable `session <-> member_id` bindings, wake-listening state, and harness
leases. It never imports `_delivery` or `_coordinator` and never invokes
harness message-submission drivers.
"""

import asyncio
import hashlib
import json
import logging
import secrets
import sqlite3
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field, replace
from functools import partial
from time import monotonic

from ._binding_types import (
    BindingTransition,
    ConfirmedBinding,
    DisplacedNotice,
    Lease,
    TransitionListener,
    WakeTarget,
)
from ._config import Binding, ConfigError, owner_key, ticket_grant
from ._console_data import ConsoleSession
from ._notices import binding_scope
from ._protocol import is_integer, is_string, is_uuid
from ._reachability import (
    DSH_BLOCKER_ACTIONS,
    POLL_FRESH_SECONDS,
    WakeOutcomes,
    dsh_driver_blocker,
    reachability_report,
    restricts_senders,
    wake_readiness,
    with_polling,
)
from ._upstream import NoTurn, console_account_owner, unavailable
from .ipc import ClientError
from .wake_driver import HARNESS_KINDS, owned_socket


def _dm_wake_policy(senders: list[str]) -> str:
    if senders == ["*"]:
        return "all"
    return "allowlist" if senders else "disabled"


BINDING_FIELDS = {
    "binding_epoch",
    "binding_pinned",
    "bound",
    "bound_harness",
    "bound_session_key",
    "wake_batches",
    "wake_connected",
    "cooldown_until",
    "cooldown_remaining_seconds",
    "owner_id",
}
PERSISTED_LEASE_KINDS = frozenset({"codex", "kimi", "antigravity", "dsh", "zcode"})
# An owed release of a rejected session's binding is retried at this pace.
REJECTED_RELEASE_RETRY_SECONDS = 5
REJECTED_RELEASE_RETRY_LIMIT_SECONDS = 60
# One attempt for one session, in total. An approval of that session waits for
# it, so it stays far below the owner IPC limit on every platform.
REJECTED_RELEASE_ATTEMPT_SECONDS = 8
# A credential the Server refuses may still be bound by a request this Client gave
# up on. Refusals settle the owed release only across this quiet period: four
# times the longest wait for a Server answer (SERVER_READ_SECONDS on Windows).
REJECTED_RELEASE_QUIET_SECONDS = 120
SESSION_KEY = partial(is_string, limit=128)
TOKEN = partial(is_string, limit=4096)
ROLE = partial(is_string, limit=200)


def valid_session(value):
    return (
        value is None
        or isinstance(value, dict)
        and set(value) == {"id", "kind"}
        and SESSION_KEY(value["id"])
        and value["kind"] in HARNESS_KINDS
    )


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
    unbound: bool = False
    displaced_info: dict | None = None
    binding_epoch: int = 1
    wake_connected: bool = True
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
    # Loop time of the Agent's last teamup_notifications call (poll fallback, #341).
    last_poll_at: float | None = None
    # Set once wake failed within the window while the Agent polled (#341 review F6).
    failing_latched: bool = False
    workers: list = field(default_factory=list)
    pending_bind: tuple[str, str] | None = field(default=None, repr=False)
    reconcile_hold: bool = False

    @property
    def identity(self) -> tuple[str, str]:
        return self.binding.harness_instance_id, self.binding.session_key


PreUnbindHook = Callable[[WakeTarget], Awaitable[None]]
RetirementCheck = Callable[[Session], Awaitable[bool]]
SessionStarter = Callable[[Session], None]
SessionStopper = Callable[[Session], None]


class BindingManager:
    """Authoritative Client owner of session credentials, member bindings, and leases."""

    def __init__(
        self,
        config,
        upstream,
        notices,
        notifier,
        drivers,
        *,
        signed_in_console: bool = False,
        dsh_connect=None,
        dsh_state_reader=None,
    ):
        self.server_url = config.server_url
        self.secure_private = getattr(config, "secure_private", True) is True
        self._signed_in_console = signed_in_console and config.account_token is not None
        self.account_token = config.account_token
        self._account_verification = asyncio.Lock()
        self._account_verified = False
        self.account_owner: str | None = None
        self.registration_token = config.account_token or config.enrollment_key
        self.owner_key = owner_key(config)
        server_socket = getattr(config, "server_socket", None)
        profile = f"{self.server_url}\0{server_socket or ''}"
        self.server_profile = (
            config.remember_scope
            if getattr(config, "managed_ssh", None) is not None
            else hashlib.sha256(profile.encode()).hexdigest()
        )
        self.state_profile = (
            self.server_url if server_socket is None else self.server_profile
        )
        self._upstream = upstream
        self._notices = notices
        self._dsh_state = getattr(config, "dsh_state", None)
        self._dsh_connect = dsh_connect
        self._dsh_state_reader = dsh_state_reader
        self._notifier = notifier
        self._drivers = drivers
        self._static = {
            binding.binding_key: (binding.harness_instance_id, binding.session_key)
            for binding in config.bindings
        }
        self._static_bindings = {
            binding.binding_key: binding for binding in config.bindings
        }
        # A reassigned static credential is a different approval. Keep a CLI
        # rotation across restarts only while the configured credential matches.
        self._static_record_profiles = {
            (binding.harness_instance_id, binding.session_key): "static:"
            + binding_scope(self.state_profile, binding)
            for binding in config.bindings
        }
        self._codex_static = {
            (binding.codex_install, binding.session_key.lower()): self._static[
                binding.binding_key
            ]
            for binding in config.bindings
            if binding.codex_install is not None
        }
        self._launcher_warning_until: float | None = None
        self._installs = {install.binding_key: install for install in config.installs}
        self._install_harnesses = {
            install.harness_instance_id for install in config.installs
        }
        # A grant issues Antigravity call tickets for its installation, nothing else.
        self._ticket_grants = {
            grant: install.harness_instance_id
            for install in config.installs
            if (grant := ticket_grant(config, install.harness_instance_id)) is not None
        }
        self.leases: dict[tuple[str, str], Lease] = {}
        self.sessions: dict[tuple[str, str], Session] = {}
        self.revision = 0
        self.retired = notices.retired_sessions(self.state_profile)
        self.pending_retirements: dict[tuple[str, str], tuple[Session, dict]] = {}
        self._listeners: list[TransitionListener] = []
        self._pre_unbind_hook: PreUnbindHook | None = None
        self._start_session: SessionStarter | None = None
        self._stop_session: SessionStopper | None = None
        self._on_invalidate_binding: Callable[[Session], None] | None = None
        self._on_invalidate_rooms: Callable[[Session, str | None], None] | None = None
        self._watching = False
        self._sync_retirement: RetirementCheck | None = None
        self._binding_changes = asyncio.Lock()
        # Set while a rejected session may still hold a member binding on the Server.
        self._release_owed = asyncio.Event()
        self._release_locks: dict[tuple[str, str], list] = {}
        # When the Server first refused every credential of a rejected session.
        self._refused_since: dict[tuple[str, str], float] = {}
        self._release_owed.set()

        saved_bindings = notices.session_member_bindings(self.state_profile)
        for binding in config.bindings:
            identity = (binding.harness_instance_id, binding.session_key)
            if identity not in self.retired:
                saved = notices.session_member_binding(
                    self._record_profile(identity), identity
                )
                self._add_session(binding, saved)
        pending_sessions = set()
        for row in notices.sessions():
            identity = (row["harness_instance_id"], row["session_key"])
            if identity[0] not in self._install_harnesses or identity in self.retired:
                continue
            if row["state"] == "approved":
                self._add_session(
                    self._session_binding(row), saved_bindings.get(identity)
                )
            elif row["state"] == "pending":
                pending_sessions.add(identity)
        for identity, (kind, address) in notices.session_leases().items():
            if kind not in PERSISTED_LEASE_KINDS or not (
                identity in self.sessions or identity in pending_sessions
            ):
                notices.delete_session_lease(*identity)
                continue
            self.identify(identity, kind)
            notices.set_session_harness(*identity, kind)
            self.leases[identity] = Lease(kind, address)

    @property
    def signed_in_console(self) -> bool:
        return self._signed_in_console

    def set_lifecycle_callbacks(
        self,
        *,
        start_session: SessionStarter,
        stop_session: SessionStopper,
        invalidate_binding: Callable[[Session], None],
        invalidate_rooms: Callable[[Session, str | None], None],
        pre_unbind: PreUnbindHook | None = None,
        sync_retirement: RetirementCheck | None = None,
    ) -> None:
        self._start_session = start_session
        self._stop_session = stop_session
        self._on_invalidate_binding = invalidate_binding
        self._on_invalidate_rooms = invalidate_rooms
        self._pre_unbind_hook = pre_unbind
        self._sync_retirement = sync_retirement

    def set_watching(self, watching: bool) -> None:
        self._watching = watching

    def subscribe_transitions(self, listener: TransitionListener) -> Callable[[], None]:
        self._listeners.append(listener)

        def unsubscribe() -> None:
            with suppress(ValueError):
                self._listeners.remove(listener)

        return unsubscribe

    def _emit(self, transition: BindingTransition) -> None:
        for listener in tuple(self._listeners):
            listener(transition)

    @staticmethod
    def _session_binding(row: dict) -> Binding:
        return Binding(
            binding_key="",
            member_token=row["member_token"],
            harness_instance_id=row["harness_instance_id"],
            session_key=row["session_key"],
            harness=row["harness"],
        )

    def _record_profile(self, identity: tuple[str, str]) -> str:
        return self._static_record_profiles.get(identity, self.state_profile)

    def _add_session(self, binding: Binding, saved: dict | None = None) -> Session:
        if saved is not None and saved.get("member_token"):
            binding = Binding(
                binding_key=binding.binding_key,
                member_token=saved["member_token"],
                harness_instance_id=binding.harness_instance_id,
                session_key=binding.session_key,
                codex_install=binding.codex_install,
                harness=binding.harness,
            )
        scope = (
            saved["scope"]
            if saved is not None and saved.get("scope")
            else binding_scope(self.state_profile, binding)
        )
        member, owner, retirement = self._notices.binding_member(scope) or (
            None,
            None,
            None,
        )
        unbound = False
        displaced_info = None
        epoch = 1
        wake_connected = True
        if saved is not None:
            epoch = int(saved.get("binding_epoch") or 1)
            wake_connected = bool(saved.get("wake_connected", True))
            if saved["state"] == "unbound":
                unbound = True
                member = None
                wake_connected = False
                owner = retirement = None
            elif saved["state"] == "displaced":
                displaced_info = (
                    json.loads(saved["displaced_by"])
                    if saved.get("displaced_by")
                    else {"member_id": saved.get("member_id")}
                )
                member = None
                wake_connected = False
                owner = retirement = None
            elif saved.get("member_id") and member is None:
                member = saved["member_id"]
        if member is not None:
            scope = self._notices.canonical_member_scope(
                self.state_profile, member, scope
            )
        self.revision += 1
        session = Session(
            binding,
            scope,
            self.revision,
            kind=binding.harness,
            member_id=member,
            owner_id=owner,
            retirement_generation=retirement,
            unbound=unbound,
            displaced_info=displaced_info,
            binding_epoch=epoch,
            wake_connected=wake_connected,
            retryable_from_revision=self.revision if member is not None else None,
            pending_bind=self._notices.pending_bind(
                self._record_profile(
                    (binding.harness_instance_id, binding.session_key)
                ),
                (binding.harness_instance_id, binding.session_key),
            ),
        )
        if (
            member is None
            and not unbound
            and session.pending_bind is None
            and displaced_info is None
            and not self._signed_in_console
        ):
            session.identity_ready.set()
        self.sessions[session.identity] = session
        if (
            self._watching
            and not unbound
            and displaced_info is None
            and self._start_session
        ):
            self._start_session(session)
        return session

    def advance_binding(self, session: Session) -> None:
        self.revision += 1
        session.revision = self.revision

    def suspend_binding(
        self, session: Session, *, inconsistent: bool = False, retryable: bool = True
    ) -> None:
        had_read_scope = (
            session.identity_ready.is_set()
            or session.retryable_from_revision is not None
        )
        if inconsistent or not retryable:
            session.retryable_from_revision = None
        elif (
            session.identity_ready.is_set()
            and session.member_id is not None
            and session.retryable_from_revision is None
        ):
            session.retryable_from_revision = session.revision
        changed = inconsistent and not session.inconsistent
        if session.identity_ready.is_set() or session.inconsistent != inconsistent:
            self.advance_binding(session)
        session.inconsistent = inconsistent
        session.identity_ready.clear()
        session.presence_ready.clear()
        session.inbox_changed.set()
        if changed and self._on_invalidate_binding is not None:
            self._on_invalidate_binding(session)
        elif not retryable and had_read_scope and self._on_invalidate_rooms is not None:
            self._on_invalidate_rooms(session, None)

    def suspended(self, session: Session) -> bool:
        return (
            session.retirement_generation is not None
            or session.identity in self.pending_retirements
        )

    @staticmethod
    def retired_error() -> ClientError:
        return ClientError("member_retired", "This TeamUp identity has been retired")

    @staticmethod
    def retirement_pending_error() -> ClientError:
        return ClientError(
            "retirement_pending",
            "This TeamUp identity is awaiting retirement confirmation",
        )

    @staticmethod
    def member_changed_error() -> ClientError:
        return ClientError(
            "member_identity_changed", "The approved TeamUp member has changed"
        )

    @staticmethod
    def unbound_error() -> ClientError:
        return ClientError(
            "binding_unbound",
            "This session has no active TeamUp member binding. Call "
            "teamup_binding_status and teamup_connect_binding, or teamup_register.",
        )

    @staticmethod
    def displaced_error(info: dict) -> ClientError:
        holder_h = info.get("displaced_by_harness")
        holder_s = info.get("displaced_by_session_key")
        holder = (
            f"{holder_h}/{holder_s}"
            if holder_h and holder_s
            else holder_s or holder_h or "another session"
        )
        return ClientError(
            "binding_displaced",
            f"Your TeamUp binding is disconnected and now belongs to {holder}. "
            "Do NOT reconnect or attempt to reclaim this binding unless your human "
            "user explicitly instructs you in a new prompt.",
        )

    def require_approved(self, session: Session) -> None:
        if (
            session.identity in self.retired
            or session.identity in self.pending_retirements
        ):
            raise self.retired_error()
        if session.retirement_generation is not None:
            raise self.retirement_pending_error()
        if self.sessions.get(session.identity) is not session:
            raise ClientError("not_found", "Unknown or unapproved session")

    def require_binding(self, session: Session, revision: int | None = None) -> None:
        self.require_approved(session)
        if session.displaced_info is not None:
            raise self.displaced_error(session.displaced_info)
        if session.unbound:
            raise self.unbound_error()
        if session.inconsistent:
            raise self.member_changed_error()
        if not session.identity_ready.is_set() or (
            revision is not None and revision != session.revision
        ):
            raise unavailable()

    def require_session_binding(
        self, identity: tuple[str, str], revision: int | None = None
    ) -> None:
        session = self.sessions.get(identity)
        if session is None:
            raise ClientError("not_found", "Unknown or unapproved session")
        self.require_binding(session, revision)

    def is_static(self, identity: tuple[str, str]) -> bool:
        return identity in self._static.values()

    def installation_id(self, key: str) -> str | None:
        install = self._installs.get(key)
        return install.harness_instance_id if install else None

    def install_harnesses(self) -> set[str]:
        return set(self._install_harnesses)

    def ticket_installation(self, key: str) -> str | None:
        """The installation a ticket grant may issue Antigravity tickets for."""
        # Each comparison takes the same time whatever the key. Returning at the
        # match shows only which installation an already valid grant belongs to;
        # a key that matches nothing is compared against every grant.
        if not isinstance(key, str) or not key.isascii():
            return None  # A grant is ASCII; anything else matches none and cannot be encoded.
        for grant, installation in self._ticket_grants.items():
            if secrets.compare_digest(key.encode(), grant.encode()):
                return installation
        return None

    def static_identities(self) -> dict[tuple[str, str], str]:
        return dict.fromkeys(self._static.values(), "approved")

    def static_harnesses(self) -> dict[tuple[str, str], str | None]:
        return {
            self._static[binding.binding_key]: binding.harness
            for binding in self._static_bindings.values()
        }

    # Account & Member Verification -----------------------------------------

    async def verify_account(self) -> str | None:
        if not self._signed_in_console:
            return None
        async with self._account_verification:
            if not self._account_verified:
                self.account_owner = await self.verify_console_account()
                self._account_verified = True
        return self.account_owner

    async def verify_console_account(
        self, *, include_session_status: bool = False
    ) -> str | None:
        # A headless Client's saved account token also backs the Console's
        # session check (#675), so an account token is enough to ask.
        if not self._signed_in_console and not self.account_token:
            return None
        return await console_account_owner(
            self._upstream.request,
            self.account_token,
            include_session_status=include_session_status,
        )

    async def verify_session_owner(
        self, session: Session, owner_id: str | None
    ) -> None:
        if (
            self._signed_in_console
            and owner_id is not None
            and await self.verify_account() != owner_id
        ):
            self.suspend_binding(session, inconsistent=True)
            raise self.member_changed_error()

    async def confirm_member(
        self, session: Session, profile: dict, owner_id: str | None = None
    ) -> dict:
        self.require_approved(session)
        member_id = profile.get("member_id")
        if not isinstance(member_id, str) or not is_uuid(member_id):
            if session.member_id is not None:
                self.suspend_binding(session, inconsistent=session.inconsistent)
            raise unavailable()
        member_id = member_id.lower()
        if session.member_id is not None and session.member_id != member_id:
            self.suspend_binding(session, inconsistent=True)
            raise self.member_changed_error()
        revision = session.revision
        await self.verify_session_owner(session, owner_id or session.owner_id)
        self.require_approved(session)
        if session.displaced_info is not None:
            raise self.displaced_error(session.displaced_info)
        if session.unbound:
            raise self.unbound_error()
        if revision != session.revision:
            raise unavailable()
        if owner_id is not None:
            if not is_string(owner_id, 256):
                raise unavailable()
            if session.owner_id is not None and session.owner_id != owner_id:
                self.suspend_binding(session, inconsistent=True)
                raise self.member_changed_error()
        canonical_scope = self._notices.canonical_member_scope(
            self.state_profile, member_id, session.scope
        )
        if canonical_scope != session.scope:
            previous = self._notices.binding_member(session.scope)
            if previous is not None and previous[0] != member_id:
                self.suspend_binding(session, inconsistent=True)
                raise self.member_changed_error()
            self._notices.migrate_scope_rows(session.scope, canonical_scope)
            session.scope = canonical_scope
        if session.member_id is None or (
            owner_id is not None and session.owner_id is None
        ):
            association = self._notices.confirm_binding_member(
                session.scope, member_id, owner_id
            )
            session.member_id, session.owner_id, session.retirement_generation = (
                association
            )
            self.require_approved(session)
            session.retryable_from_revision = None
            self.advance_binding(session)
            if member_id != session.member_id or (
                owner_id is not None and owner_id != session.owner_id
            ):
                self.suspend_binding(session, inconsistent=True)
                raise self.member_changed_error()
        self._notices.sync_member_wake_permission(
            self.state_profile, member_id, *session.identity
        )
        if is_integer(profile.get("binding_epoch"), 1):
            session.binding_epoch = int(profile["binding_epoch"])
        if isinstance(profile.get("wake_connected"), bool):
            session.wake_connected = profile["wake_connected"]
        # The Server holds one member per session, so this confirmation ends an
        # unanswered release request for any other member or an earlier epoch.
        self._supersede_release_record(
            session.identity, member_id, profile.get("binding_epoch")
        )
        session.unbound = False
        session.displaced_info = None
        if session.inconsistent:
            if self._on_invalidate_binding is not None:
                self._on_invalidate_binding(session)
            session.inconsistent = False
        if not session.identity_ready.is_set():
            session.notices_changed.set()
            session.harness_changed.set()
        session.identity_ready.set()
        session.presence_ready.set()
        return profile

    async def _sync_displacement(
        self, session: Session, sync_retirement: RetirementCheck
    ) -> ClientError | None:
        if await sync_retirement(session):
            return self.retired_error()
        return await self.reconcile_displacement(session)

    async def reconcile_displacement(self, session: Session) -> ClientError | None:
        """Check the stale credential's own receipt before changing local authority."""
        if (
            session.identity in self.retired
            or session.identity in self.pending_retirements
        ):
            return self.retired_error()
        if session.displaced_info is not None:
            return self.displaced_error(session.displaced_info)
        if session.unbound:
            return self.unbound_error()
        binding = session.binding
        try:
            info = await self._upstream.request(
                "GET", "/members/me/displacement", binding.member_token
            )
        except ClientError as exc:
            if exc.code == "member_retired":
                return self.retired_error()
            if exc.code in {"not_found", "not_registered", "unauthorized"}:
                return None
            raise
        if (
            self.sessions.get(session.identity) is not session
            or session.identity in self.pending_retirements
            or binding is not session.binding
        ):
            raise unavailable()
        kind = info.get("kind")
        member_id = info.get("member_id")
        epoch = info.get("binding_epoch")
        if (
            kind not in {"released", "displaced"}
            or not isinstance(member_id, str)
            or not is_uuid(member_id)
            or not is_integer(epoch, 1)
            or session.member_id is not None
            and (
                session.member_id != member_id.lower() or epoch <= session.binding_epoch
            )
        ):
            raise unavailable()
        if kind == "released":
            self._apply_local_unbound(session, member_id.lower(), epoch)
            return self.unbound_error()
        self._apply_local_displacement(session, info)
        assert session.displaced_info is not None
        return self.displaced_error(session.displaced_info)

    def _detach(
        self,
        session: Session,
        member_id: str,
        epoch: int,
        displacement: dict | None = None,
    ) -> None:
        # Store the old session's receipt and cancel its superseded retirement
        # intent together. Room and delivery state still belongs to the member.
        self._notices.save_session_member_binding(
            self._record_profile(session.identity),
            session.identity,
            member_id=member_id,
            member_token=session.binding.member_token,
            scope=session.scope,
            binding_epoch=epoch,
            wake_connected=False,
            state="displaced" if displacement is not None else "unbound",
            displaced_by=json.dumps(displacement) if displacement is not None else None,
            canceled_retirement=session.retirement_generation,
        )
        session.unbound = displacement is None
        session.displaced_info = displacement
        session.wake_connected = session.inconsistent = session.reconcile_hold = False
        session.binding_epoch = epoch
        session.retryable_from_revision = None
        self.advance_binding(session)
        session.identity_ready.clear()
        session.presence_ready.clear()
        session.inbox_changed.set()
        session.harness_changed.set()
        if session.member_id is not None and self._on_invalidate_rooms is not None:
            self._on_invalidate_rooms(session, None)
        session.member_id = session.owner_id = session.retirement_generation = None
        if self._stop_session is not None:
            self._stop_session(session)

    def _apply_local_unbound(
        self, session: Session, member_id: str, binding_epoch: int
    ) -> None:
        self._detach(session, member_id, binding_epoch)
        self._emit(
            BindingTransition(
                "released", member_id, session.scope, binding_epoch, session.identity
            )
        )

    def _apply_local_displacement(self, session: Session, info: dict) -> None:
        member_id = str(info["member_id"]).lower()
        epoch = info["binding_epoch"]
        if (
            session.displaced_info is not None
            and session.displaced_info.get("member_id") == member_id
            and session.displaced_info.get("binding_epoch") == epoch
        ):
            return
        name = str(info.get("name") or info.get("role_description") or member_id)
        payload = {
            "member_id": member_id,
            "member_name": name,
            "binding_epoch": epoch,
            "displaced_by_harness": info.get("displaced_by_harness"),
            "displaced_by_session_key": info.get("displaced_by_session_key"),
            "cooldown_until": info.get("cooldown_until"),
            "cooldown_remaining_seconds": int(
                info.get("cooldown_remaining_seconds") or 0
            ),
            "message": self.displaced_error(info).message,
        }
        notice = DisplacedNotice(
            identity=session.identity,
            scope=session.scope,
            member_id=member_id,
            member_name=name,
            displaced_by_harness=info.get("displaced_by_harness"),
            displaced_by_session_key=info.get("displaced_by_session_key"),
            lease=self.leases.get(session.identity),
            cooldown_remaining_seconds=payload["cooldown_remaining_seconds"],
        )
        self._detach(session, member_id, epoch, payload)
        self._emit(
            BindingTransition(
                "displaced",
                member_id,
                session.scope,
                epoch,
                session.identity,
                displaced=notice,
            )
        )

    async def read_member(
        self,
        session: Session,
        sync_retirement: Callable[[Session], Awaitable[bool]],
    ) -> dict:
        self.require_approved(session)
        if session.pending_bind is not None:
            recovered = await self._recover_bind(session)
            if recovered is not None:
                return recovered
        if session.displaced_info is not None:
            raise self.displaced_error(session.displaced_info)
        if session.unbound:
            raise self.unbound_error()
        binding = session.binding
        try:
            profile = await self._upstream.request(
                "GET",
                "/members/me",
                session.binding.member_token,
                query={
                    "include_owner": "true", "include_binding": "true",
                    "include_wake_batches": "true",
                },
            )
        except ClientError as exc:
            self.require_approved(session)
            if isinstance(exc, NoTurn):
                raise  # The check never left the Client, so the binding stands.
            if exc.code in {"not_registered", "unauthorized"}:
                resolved = await self._sync_displacement(session, sync_retirement)
                if resolved is not None:
                    raise resolved from None
                self.require_approved(session)
                if session.member_id is not None:
                    self.suspend_binding(session, inconsistent=True)
                    raise self.member_changed_error() from None
            elif session.member_id is not None and not session.inconsistent:
                self.suspend_binding(session, retryable=exc.code == "unavailable")
            raise
        self.require_approved(session)
        if (
            binding is not session.binding
            or session.unbound
            or session.displaced_info is not None
        ):
            raise self.member_changed_error()
        owner_id = profile.get("owner_id")
        if ("owner_id" in profile or self.account_owner is not None) and not is_string(
            owner_id, 256
        ):
            self.suspend_binding(session, inconsistent=session.inconsistent)
            raise unavailable()
        cleaned = dict(profile)
        cleaned.pop("owner_id", None)
        confirmed = await self.confirm_member(session, cleaned, owner_id)
        if (
            "binding_pinned" in profile
            and (
                profile["binding_pinned"] is None
                or self.is_static(session.identity)
                and not profile["binding_pinned"]
            )
            and self.account_token
        ):
            # An upgraded Server pins unknown legacy bindings until their original
            # authenticated Client confirms the original session and credential.
            try:
                await self._upstream.request(
                    "POST",
                    "/members",
                    self.account_token,
                    body={
                        "member_token": binding.member_token,
                        "session_key": binding.session_key,
                        "harness_instance_id": binding.harness_instance_id,
                        "role_description": profile["role_description"],
                        "binding_pinned": self.is_static(session.identity),
                    },
                    member_auth=False,
                )
            except ClientError as exc:
                if exc.code != "unauthorized":
                    raise
        if session.reconcile_hold:
            session.reconcile_hold = False
            self._transition(session, "verified")
        return confirmed

    async def verify_member(
        self,
        session: Session,
        sync_retirement: Callable[[Session], Awaitable[bool]],
    ) -> dict:
        async with session.verification:
            try:
                return await self.read_member(session, sync_retirement)
            except (OSError, sqlite3.Error):
                self.require_approved(session)
                if session.member_id is not None and not session.inconsistent:
                    self.suspend_binding(session)
                raise

    async def verify_session_member(self, identity: tuple[str, str]) -> dict:
        session = self.sessions.get(identity)
        if session is None or self._sync_retirement is None:
            raise unavailable()
        return await self.verify_member(session, self._sync_retirement)

    async def register(
        self, session: Session, params: dict, *, passive: bool = False
    ) -> dict:
        check = self._sync_retirement
        if check is None:
            raise unavailable()
        async with self._binding_changes, session.verification:
            try:
                profile = await self.read_member(session, check)
            except ClientError as exc:
                if exc.code == "binding_unbound" and not passive:
                    self.reset_unbound_session_for_enroll(session)
                elif exc.code not in {"not_registered", "unauthorized"}:
                    raise
                self.require_approved(session)
                if session.pending_bind is not None:
                    raise unavailable()
                if not self.registration_token:
                    raise ClientError(
                        "unauthorized", "Sign in to register this binding"
                    )
                binding = session.binding
                owner_id = await self.verify_account()
                self.require_approved(session)
                body = {
                    **params,
                    "harness_instance_id": binding.harness_instance_id,
                    "session_key": binding.session_key,
                    "member_token": binding.member_token,
                }
                try:
                    profile = await self._upstream.request(
                        "POST",
                        "/members",
                        self.registration_token,
                        body={
                            **body,
                            "binding_pinned": self.is_static(session.identity),
                        },
                        member_auth=False,
                    )
                except ClientError as err:
                    if err.code == "member_retired":
                        await check(session)
                    if err.code != "invalid_request":
                        raise
                    # Earlier Servers do not recognize the pin flag. They also
                    # have no takeover route. Upon upgrade they default to pinned.
                    profile = await self._upstream.request(
                        "POST",
                        "/members",
                        self.registration_token,
                        body=body,
                        member_auth=False,
                    )
                profile = await self.confirm_member(session, profile, owner_id)
            if (
                self._watching
                and not session.workers
                and self._start_session is not None
            ):
                self._start_session(session)
            session.registered.set()
            return {k: v for k, v in profile.items() if k not in BINDING_FIELDS}

    # Caller Resolution & Leases --------------------------------------------

    def launcher_warning(self) -> str | None:
        """A profile-local diagnostic. Unmatched keys cannot identify a session."""
        if self._launcher_warning_until is None or monotonic() >= self._launcher_warning_until:
            return None
        return (
            "This Client recently rejected an unknown binding key. An MCP launcher may be stale. "
            "Check that TEAMUP_SOCKET and TEAMUP_BINDING_KEY match this profile."
        )

    def identity(self, key: str, session_ref: dict | None):
        if identity := self._static.get(key):
            binding = self._static_bindings[key]
            active = self.sessions.get(identity)
            if session_ref is None and (
                binding.harness == "antigravity"
                or (active is not None and active.kind == "antigravity")
            ):
                raise ClientError(
                    "unauthorized",
                    "Antigravity requires a conversation UUID on every request. "
                    "Reconnect using --identity-source antigravity.",
                )
            if session_ref is not None and session_ref["kind"] == "antigravity" and binding.harness is None:
                raise ClientError(
                    "unauthorized",
                    "Antigravity needs a matching typed binding or a per-session installation.",
                )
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
                    "Configure a per-session install with teamup-client init-install. "
                    "If this process was launched from inside a Claude Code session, "
                    "relaunch teamup-mcp with --identity-source standalone.",
                )
            return identity, None
        install = self._installs.get(key)
        if install is None and self.ticket_installation(key) is not None:
            raise ClientError(
                "unauthorized", "This credential only issues Antigravity call tickets."
            )
        if install is None:
            now = monotonic()
            if self._launcher_warning_until is None or now >= self._launcher_warning_until:
                self._launcher_warning_until = now + 300
            raise ClientError(
                "unauthorized",
                "Unknown local binding. Check that TEAMUP_SOCKET and TEAMUP_BINDING_KEY "
                "match the same Client profile. If the install key changed, update the "
                "private MCP launcher entry and restart the MCP process.",
            )
        if session_ref is None:
            raise ClientError(
                "invalid_request", "This install needs a session ID from its harness"
            )
        identity = (install.harness_instance_id, session_ref["id"])
        if session_ref["kind"] == "antigravity":
            # Never create a new approval or credential for a case variant.
            instance, native = identity
            spellings = self._notices.uuid_session_keys(instance, native)
            for records in (self.retired, self.pending_retirements):
                spellings.update(
                    key for owner, key in records
                    if owner == instance and key.lower() == native.lower()
                )
            if len(spellings) > 1:
                raise ClientError(
                    "unauthorized",
                    "Ambiguous Antigravity conversation. Ask the owner to review duplicate sessions.",
                )
            if spellings:
                identity = (instance, next(iter(spellings)))
        if (
            session_ref["kind"] == "codex"
            and (static := self._codex_static.get((identity[0], identity[1].lower())))
            and identity not in self.retired
            and self._notices.session(*identity) is None
        ):
            return static, None
        return identity, install

    def identify(self, identity: tuple[str, str], kind: str) -> None:
        session = self.sessions.get(identity)
        if session is None:
            return
        if session.kind is not None and session.kind != kind:
            raise ClientError("unauthorized", "The session harness kind has changed")
        if session.kind is None:
            session.kind = kind
            session.harness_changed.set()
            session.reachability_changed.set()

    async def resolve(
        self, identity: tuple[str, str], install, session_ref: dict | None
    ) -> Session:
        if install is None:
            if identity not in self.sessions:
                raise ClientError("unauthorized", "Unknown or inactive static session")
            if session_ref is not None:
                self.identify(identity, session_ref["kind"])
                if session_ref["kind"] in PERSISTED_LEASE_KINDS:
                    self.set_lease(
                        identity, Lease(session_ref["kind"], session_ref["id"])
                    )
            return self.sessions[identity]
        assert session_ref is not None
        self.identify(identity, session_ref["kind"])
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
            self.set_lease(identity, Lease(session_ref["kind"], session_ref["id"]))
        if row["state"] == "pending":
            raise ClientError(
                "session_pending",
                "Ask the owner to run: teamup-client sessions --config <path> "
                f"approve {identity[0]} {identity[1]}",
            )
        return self.sessions.get(identity) or self._add_session(
            self._session_binding(row),
            self._notices.session_member_binding(self.state_profile, identity),
        )

    def _refresh_dsh_state(self, kind) -> None:
        """Re-read the DSH state configuration the connect writer owns."""
        if kind != "dsh" or self._dsh_connect is None:
            return
        read, value = self._dsh_connect()
        if read:
            self._dsh_state = value

    def set_lease(self, identity: tuple[str, str], lease: Lease) -> Lease:
        self.identify(identity, lease.kind)
        if lease.kind not in PERSISTED_LEASE_KINDS or lease.token is not None:
            self._notices.delete_session_lease(*identity)
        current = self.leases.get(identity)
        if (
            current is not None
            and (current.kind, current.address) == (lease.kind, lease.address)
            and current.token == lease.token
        ):
            return current
        if lease.kind in PERSISTED_LEASE_KINDS and lease.token is None:
            self._notices.set_session_lease(*identity, lease.kind, lease.address)
        self.leases[identity] = lease
        self._refresh_dsh_state(lease.kind)
        if session := self.sessions.get(identity):
            session.harness_changed.set()
            session.reachability_changed.set()
        return lease

    def attach(
        self, key: str, session_ref: dict | None, params: dict
    ) -> Callable[[], None]:
        if not (
            session_ref is not None
            and session_ref["kind"] == "claude-code"
            and set(params) == {"address", "token"}
            and TOKEN(params["token"])
            and owned_socket(params["address"])
        ):
            raise ClientError("invalid_request", "Invalid session attachment")
        identity, _ = self.identity(key, session_ref)
        session = self.sessions.get(identity)
        if identity in self.retired or identity in self.pending_retirements:
            raise self.retired_error()
        if session is not None and session.retirement_generation is not None:
            raise self.retirement_pending_error()
        if session is not None and session.inconsistent:
            raise self.member_changed_error()
        self.identify(identity, session_ref["kind"])
        lease = self.set_lease(
            identity, Lease("claude-code", params["address"], params["token"])
        )

        def release() -> None:
            if self.leases.get(identity) is lease:
                del self.leases[identity]
                if active := self.sessions.get(identity):
                    active.reachability_changed.set()

        return release

    # BindingView Implementation (consumed by DeliveryManager) ---------------

    def wake_supported(self, session: Session) -> bool:
        return session.kind is not None and self._drivers.get(session.kind) is not None

    def dm_allowed(self, identity: tuple[str, str], notice: dict) -> bool:
        sender = notice.get("sender_member_id")
        if not self.secure_private:
            return False
        if notice.get("kind") != "dm" or not isinstance(sender, str) or not is_uuid(sender):
            return False
        session = self.sessions.get(identity)
        if session is None or session.pending_bind is not None or session.reconcile_hold:
            return False
        try:
            self.require_binding(session)
        except ClientError:
            return False
        senders = self._notices.dm_wake_senders(session.scope)
        return _dm_wake_policy(senders) == "all" or sender.lower() in senders

    def wake_allowed(self, identity: tuple[str, str], notice: dict) -> bool:
        session = self.sessions.get(identity)
        if (
            session is None
            or self.suspended(session)
            or session.unbound
            or session.displaced_info is not None
            or not session.wake_connected
            or not session.identity_ready.is_set()
            or not self.wake_supported(session)
        ):
            return False
        if notice.get("kind") == "dm":
            return self.dm_allowed(identity, notice)
        allowed = self._notices.wake(
            *identity,
            server_url=self.state_profile,
            member_id=session.member_id,
        )
        if allowed is None:
            return self._notices.console_wake_enabled()
        return notice["room_id"] in allowed["rooms"] and (
            not allowed["senders"] or notice["sender_member_id"] in allowed["senders"]
        )

    def wake_policy_key(self, identity: tuple[str, str]) -> tuple:
        """Everything room-mention `wake_allowed` reads, so callers can skip rechecks."""
        session = self.sessions.get(identity)
        if session is None:
            return (None,)
        return (
            self.suspended(session),
            session.unbound,
            session.displaced_info is not None,
            session.wake_connected,
            session.identity_ready.is_set(),
            self.wake_supported(session),
            session.member_id,
            json.dumps(
                self._notices.wake(
                    *identity, server_url=self.state_profile, member_id=session.member_id,
                ),
                sort_keys=True,
            ),
            self._notices.console_wake_enabled(),
        )

    def catch_up_permitted(
        self, identity: tuple[str, str], room_id: str, drivers: dict
    ) -> bool:
        session = self.sessions.get(identity)
        if session is None or session.unbound or session.displaced_info is not None:
            return False
        if not session.wake_connected:
            return False
        if session.kind is None:
            if not drivers:
                return False
        elif drivers.get(session.kind) is None:
            return False
        allowed = self._notices.wake(
            *identity,
            server_url=self.state_profile,
            member_id=session.member_id,
        )
        if allowed is None:
            return self._notices.console_wake_enabled()
        return room_id in allowed["rooms"] and not allowed["senders"]

    def wake_target(self, identity: tuple[str, str]) -> WakeTarget | None:
        session = self.sessions.get(identity)
        if session is None or self.suspended(session):
            return None
        return WakeTarget(
            identity=identity,
            member_id=session.member_id,
            member_token=session.binding.member_token,
            scope=session.scope,
            revision=session.revision,
            binding_epoch=session.binding_epoch,
            wake_connected=session.wake_connected
            and not session.unbound
            and session.displaced_info is None,
            lease=self.leases.get(identity),
            session_kind=session.kind,
        )

    def record_wake_outcome(self, identity: tuple[str, str], outcome: str) -> None:
        session = self.sessions.get(identity)
        if session is not None:
            session.wake_outcomes.record(asyncio.get_running_loop().time(), outcome)
            session.reachability_changed.set()

    def reachability(self, session: Session) -> dict:
        return with_polling(self._base_reachability(session), self.polling(session))

    def polling(self, session: Session) -> bool:
        """Whether the Agent follows the poll fallback: it read its notifications within
        the freshness window and the owner did not restrict wake to selected senders."""
        last = session.last_poll_at
        if last is None or asyncio.get_running_loop().time() - last > POLL_FRESH_SECONDS:
            return False
        return not restricts_senders(self._permission(session))

    def poll_rooms(self, session: Session) -> frozenset[str] | None:
        """The rooms a polling read may return, or None when no room filter applies.

        Only while ``wake_readiness.poll`` is present with a room list: the Client, not
        the Agent, enforces the owner's room allowlist on the poll path (#341).
        """
        poll = self.wake_readiness(session)["poll"]
        if poll is None or poll["rooms"] is None:
            return None
        return frozenset(room.lower() for room in poll["rooms"])

    def _failing(self, session: Session) -> bool:
        """Recent wake failures, held while the Agent keeps polling until a wake succeeds.

        Only failures seen within the 30-minute window during the poll latch: older
        ones never make a working session fail just because it read its notifications.
        """
        now = asyncio.get_running_loop().time()
        outcomes = session.wake_outcomes
        if not self.polling(session):
            session.failing_latched = False
            return outcomes.failing(now)
        if outcomes.failing(now):
            session.failing_latched = True
            return True
        if session.failing_latched and outcomes.failing(now, sticky=True):
            return True
        session.failing_latched = False
        return False

    def _permission(self, session: Session) -> dict | None:
        return self._notices.wake(
            *session.identity, server_url=self.state_profile, member_id=session.member_id
        )

    def note_poll(self, session: Session) -> None:
        """Record an Agent's teamup_notifications call; a new poller is reported at once."""
        before = self.reachability(session)
        session.last_poll_at = asyncio.get_running_loop().time()
        # Only a real change in the report renews the heartbeat early (#341 review F10).
        if self.reachability(session) != before:
            session.reachability_changed.set()

    def _base_reachability(self, session: Session) -> dict:
        if (
            not session.wake_connected
            or session.unbound
            or session.displaced_info is not None
        ):
            return {"state": "disabled", "rooms": []}
        lease = self.leases.get(session.identity)
        return reachability_report(
            permission=self._notices.wake(
                *session.identity,
                server_url=self.state_profile,
                member_id=session.member_id,
            ),
            default_enabled=self._notices.console_wake_enabled(),
            driver_attached=lease is not None
            and self._drivers.get(lease.kind) is not None,
            failing=self._failing(session),
        )

    def wake_readiness(self, session: Session) -> dict:
        """The heartbeat report plus the blocker an Agent can act on (mcp-client-v1.md#wake-readiness)."""
        readiness = wake_readiness(
            self._base_reachability(session),
            wake_connected=session.wake_connected,
            polling=self.polling(session),
            permission=self._notices.wake(
                *session.identity,
                server_url=self.state_profile,
                member_id=session.member_id,
            ),
        )
        lease = self.leases.get(session.identity)
        kind = lease.kind if lease is not None else getattr(session, "kind", None)
        dsh_state = self._dsh_state
        if self._dsh_state_reader is not None:
            try:
                # The same profile the connect writer updates, read at report time.
                dsh_state = self._dsh_state_reader()
            except (ConfigError, OSError, ValueError):
                dsh_state = self._dsh_state
        override = dsh_driver_blocker(
            kind, self._drivers.get("dsh") is not None, dsh_state
        )
        if override is not None and readiness["blocker"] == "no_driver":
            # A DSH binding without a usable path names the reason and the fix.
            readiness = {
                **readiness,
                "blocker": override,
                "action": DSH_BLOCKER_ACTIONS[override],
            }
        return readiness

    # Swappable Member & Wake Binding Operations ----------------------------

    def reset_unbound_session_for_enroll(self, session: Session) -> None:
        """Prepare a previously released/displaced dynamic session to enroll a new member."""
        if session.displaced_info is not None:
            raise self.displaced_error(session.displaced_info)
        if not session.unbound:
            return
        if self.is_static(session.identity):
            raise self.unbound_error()
        fresh_token = secrets.token_urlsafe(32)
        updated_binding = Binding(
            binding_key=session.binding.binding_key,
            member_token=fresh_token,
            harness_instance_id=session.binding.harness_instance_id,
            session_key=session.binding.session_key,
            codex_install=session.binding.codex_install,
            harness=session.binding.harness,
        )
        session.binding = updated_binding
        session.scope = binding_scope(self.state_profile, updated_binding)
        session.member_id = None
        session.owner_id = None
        session.unbound = False
        session.displaced_info = None
        session.wake_connected = True
        session.binding_epoch = 1
        self._notices.save_session_member_binding(
            self._record_profile(session.identity),
            session.identity,
            member_id=None,
            member_token=fresh_token,
            scope=session.scope,
            binding_epoch=1,
            wake_connected=True,
            state="bound",
        )
        if self._watching and not session.workers and self._start_session is not None:
            self._start_session(session)

    async def binding_status(
        self,
        session: Session,
        sync_retirement: Callable[[Session], Awaitable[bool]],
    ) -> dict:
        bound_member = None
        self.require_approved(session)
        if session.pending_bind is not None or not (
            session.unbound or session.displaced_info is not None
        ):
            try:
                profile = await self.verify_member(session, sync_retirement)
                bound_member = {
                    **profile,
                    "binding_epoch": session.binding_epoch,
                }
            except ClientError as exc:
                if exc.code not in {
                    "not_registered",
                    "binding_unbound",
                    "binding_displaced",
                }:
                    raise
        # Verification may have confirmed a new association or recovered a binding.
        # Fence the rest of this read against changes to that verified identity.
        def binding_snapshot():
            # A pending intent can change before the binding revision advances.
            return (
                session.revision, session.member_id, session.binding_epoch,
                session.unbound, session.displaced_info, session.pending_bind,
            )

        snapshot = binding_snapshot()
        revision = session.revision

        def require_snapshot():
            self.require_approved(session)
            if binding_snapshot() != snapshot:
                raise unavailable()

        def require_recipient(member):
            require_snapshot()
            self.require_binding(session, revision)
            if (
                member["member_id"].lower() != session.member_id
                or member["binding_epoch"] != session.binding_epoch
            ):
                raise unavailable()

        account_members: list[dict] = []
        account_members_status = "sign_in_required"
        if self.account_token is not None:
            try:
                listing = await self._upstream.request(
                    "GET", "/account/members", self.account_token, member_auth=False,
                )
            except ClientError as exc:
                if exc.code not in {"unauthorized", "session_expired", "session_revoked"}:
                    raise
            else:
                if not isinstance(listing.get("members"), list):
                    raise unavailable()
                account_members = listing["members"]
                account_members_status = "ready"
        private_status = {}
        if bound_member is None or not self.secure_private:
            require_snapshot()
        else:
            require_recipient(bound_member)
            count = None
            try:
                listing = await self._upstream.request(
                    "GET", "/invitations", session.binding.member_token
                )
            except ClientError:
                # Discovery is optional. A failed lookup never means zero invitations.
                pass
            else:
                if isinstance(listing.get("invitations"), list):
                    count = len(listing["invitations"])
            require_recipient(bound_member)
            private_status = {
                "pending_invitations": count,
                "dm_wake_policy": _dm_wake_policy(self._notices.dm_wake_senders(session.scope)),
            }
        state = (
            "displaced"
            if session.displaced_info is not None
            else ("bound" if bound_member is not None else "unbound")
        )
        return {
            "session": {
                "harness_instance_id": session.identity[0],
                "session_key": session.identity[1],
                "harness": session.kind,
            },
            "state": state,
            "bound_member": bound_member,
            **private_status,
            "wake_connected": bool(bound_member is not None and session.wake_connected),
            "wake_capable": self.wake_supported(session),
            "wake_readiness": (
                self.wake_readiness(session) if state == "bound" else None
            ),
            "displaced_by": session.displaced_info,
            "server_release": "pending" if self.pending_release(session.identity) else None,
            "account_members": account_members,
            "account_members_status": account_members_status,
        }

    def _account_bearer(self, session: Session, owner: bool) -> str:
        self.require_approved(session)
        if self.account_token is None:
            raise ClientError(
                "unauthorized",
                "Sign in with a TeamUp account to change member bindings",
            )
        if self.is_static(session.identity) and not owner:
            raise ClientError(
                "binding_pinned",
                "Only the Client owner can change a configured static binding",
            )
        return self.account_token

    def _transition(self, session: Session, kind: str) -> None:
        if session.member_id is not None:
            self._emit(
                BindingTransition(
                    kind=kind,
                    member_id=session.member_id,
                    scope=session.scope,
                    binding_epoch=session.binding_epoch,
                    identity=session.identity,
                    previous_lease=self.leases.get(session.identity),
                )
            )
        session.harness_changed.set()
        session.reachability_changed.set()

    async def _hold(self, session: Session) -> None:
        target = self.wake_target(session.identity)
        self._transition(session, "hold")
        if self._pre_unbind_hook is not None and target is not None:
            await self._pre_unbind_hook(target)

    async def _restore_after_rejection(self, session, check, failure) -> None:
        # Outstanding transport failures must be reconciled by the next member
        # verification. A rejection can usually restore the incumbent at once.
        session.reconcile_hold = True
        if isinstance(failure, ClientError) and failure.code != "unavailable":
            with suppress(ClientError, OSError):
                await self.read_member(session, check)

    async def _recover_bind(
        self, session: Session, expected_epoch: int | None = None
    ) -> dict | None:
        intent = session.pending_bind
        if intent is None:
            return None
        target_id, token = intent
        try:
            profile = await self._upstream.request(
                "GET",
                "/members/me",
                token,
                query={"include_owner": "true", "include_binding": "true"},
            )
        except ClientError as exc:
            if exc.code not in {"not_registered", "unauthorized"}:
                raise
            try:
                receipt = await self._upstream.request(
                    "GET", "/members/me/displacement", token
                )
            except ClientError as lookup:
                if lookup.code in {"not_registered", "unauthorized", "not_found"}:
                    return None
                raise
            if receipt.get("member_id") == target_id and receipt.get("kind") in {
                "released",
                "displaced",
            }:
                self.require_approved(session)
                if session.pending_bind != intent or not is_integer(
                    receipt.get("binding_epoch"), 1
                ):
                    raise unavailable()
                session.binding = replace(session.binding, member_token=token)
                session.scope = self._notices.canonical_member_scope(
                    self.state_profile,
                    target_id,
                    binding_scope(self.state_profile, session.binding),
                )
                if receipt["kind"] == "displaced":
                    self._apply_local_displacement(session, receipt)
                else:
                    self._apply_local_unbound(
                        session, target_id, receipt["binding_epoch"]
                    )
                self._clear_intent(session, token)
            return None
        epoch = profile.get("binding_epoch")
        if (
            profile.get("member_id") != target_id
            or not is_integer(epoch, 1)
            or expected_epoch is not None
            and epoch != expected_epoch
            or not isinstance(profile.get("wake_connected"), bool)
            or not is_string(profile.get("owner_id"), 256)
            or (
                "bound_harness" in profile
                and profile["bound_harness"] != session.identity[0]
            )
            or (
                "bound_session_key" in profile
                and profile["bound_session_key"] != session.identity[1]
            )
        ):
            raise self.member_changed_error()
        await self.verify_session_owner(session, profile["owner_id"])
        self.require_approved(session)
        if session.pending_bind != intent:
            raise unavailable()
        previous_token = session.binding.member_token
        same_actor = (
            previous_token == token
            and session.member_id == target_id
            and session.binding_epoch == epoch
            and not session.unbound
            and session.displaced_info is None
        )
        binding = (
            session.binding
            if previous_token == token
            else replace(session.binding, member_token=token)
        )
        # The old scope may still own another member's DMs, room permissions and
        # unread mentions. Only a fresh credential or this member's own stored
        # canonical scope may select the successor's feed.
        scope = self._notices.canonical_member_scope(
            self.state_profile,
            target_id,
            binding_scope(self.state_profile, binding),
        )
        association = self._notices.binding_member(scope)
        # An authenticated, newly issued credential proves a prior holder's
        # pending retirement lost the race. Its installation may no longer be
        # configured here to observe the displacement itself.
        canceled = (
            association[2]
            if association and not same_actor and previous_token != token
            else None
        )
        self._notices.save_session_member_binding(
            self._record_profile(session.identity),
            session.identity,
            member_id=target_id,
            member_token=token,
            scope=scope,
            binding_epoch=epoch,
            wake_connected=profile["wake_connected"],
            canceled_retirement=canceled,
        )
        if same_actor:
            # An idempotent retry must leave the captured binding object and
            # the worker revision usable by active SSE/console requests.
            was_connected = session.wake_connected
            confirmed = await self.confirm_member(session, profile, profile["owner_id"])
            self._clear_intent(session, token)
            if was_connected != session.wake_connected or session.reconcile_hold:
                session.reconcile_hold = False
                self._transition(
                    session, "verified" if session.wake_connected else "wake_changed"
                )
            return confirmed
        session.binding, session.scope = binding, scope
        session.identity_ready.clear()
        session.unbound = False
        session.displaced_info = None
        session.member_id = session.owner_id = session.retirement_generation = None
        session.inconsistent = False
        self.advance_binding(session)
        self._emit(BindingTransition("hold", target_id, scope, epoch, session.identity))
        confirmed = await self.confirm_member(session, profile, profile["owner_id"])
        self._clear_intent(session, token)
        session.reconcile_hold = False
        if (
            self._stop_session is not None
            and previous_token != token
            and session.workers
        ):
            self._stop_session(session)
        if self._watching and self._start_session is not None and not session.workers:
            self._start_session(session)
        session.registered.set()
        session.inbox_changed.set()
        self._transition(session, "verified")
        return confirmed

    def _clear_intent(self, session: Session, token: str) -> None:
        self._notices.forget_bind(
            self._record_profile(session.identity), session.identity, token
        )
        session.pending_bind = None

    async def release_binding(
        self,
        session: Session,
        sync_retirement: RetirementCheck,
        *,
        owner: bool = False,
        owner_override: bool = False,
    ) -> dict:
        async with self._binding_changes, session.verification:
            account = self._account_bearer(session, owner)
            if owner_override and not owner:
                raise ClientError(
                    "unauthorized", "Only the Client owner may override a cooldown"
                )
            try:
                await self.read_member(session, sync_retirement)
            except ClientError as exc:
                if exc.code == "not_registered":
                    raise self.unbound_error() from None
                raise
            self.require_binding(session)
            member_id = session.member_id
            assert member_id is not None
            # Owner release targets the captured epoch to prevent a delayed CLI
            # action from releasing a different session after another handoff.
            body: dict
            if owner:
                route = f"/account/members/{member_id}/release"
                body = {
                    "binding_epoch": session.binding_epoch,
                    "owner_override": owner_override,
                }
            else:
                route = "/members/me/release"
                body = {"member_token": session.binding.member_token}
            try:
                await self._hold(session)
                receipt = await self._upstream.request(
                    "POST", route, account, member_auth=False, body=body
                )
                epoch = receipt.get("binding_epoch")
                if (
                    receipt.get("member_id") != member_id
                    or receipt.get("released") is not True
                    or not is_integer(epoch, 1)
                ):
                    raise unavailable()
            except (ClientError, OSError, asyncio.CancelledError) as exc:
                await self._restore_after_rejection(session, sync_retirement, exc)
                raise
            self._apply_local_unbound(session, member_id, epoch)
            return receipt

    async def connect_binding(
        self,
        session: Session,
        member_id: str,
        sync_retirement: RetirementCheck,
        *,
        force: bool = False,
        connect_wake: bool = True,
        owner: bool = False,
        owner_override: bool = False,
    ) -> dict:
        async with self._binding_changes, session.verification:
            account = self._account_bearer(session, owner)
            if owner_override and not owner:
                raise ClientError(
                    "unauthorized", "Only the Client owner may override a cooldown"
                )
            target_id = member_id.lower()
            if session.pending_bind is not None:
                # The original request may have succeeded and then lost its
                # binding to a newer transfer. A retry must deliver that receipt
                # instead of creating fresh credentials and stealing it back.
                recovered = await self._recover_bind(session)
                if recovered is None and session.pending_bind is None:
                    if session.displaced_info is not None:
                        raise self.displaced_error(session.displaced_info)
                    raise self.unbound_error()
            if (
                session.pending_bind is not None
                and session.pending_bind[0] != target_id
            ):
                raise ClientError(
                    "conflict", "Reconcile the outstanding binding change first"
                )
            if not session.unbound and session.displaced_info is None:
                try:
                    await self.read_member(session, sync_retirement)
                except ClientError as exc:
                    if exc.code not in {
                        "not_registered",
                        "binding_unbound",
                    }:
                        raise
            if session.member_id not in (None, target_id):
                raise ClientError(
                    "conflict",
                    "Release the current member before binding a different member",
                )
            incumbent = next(
                (
                    other
                    for other in self.sessions.values()
                    if other is not session and other.member_id == target_id
                ),
                None,
            )
            # The Server owns exclusivity. A cached incumbent can have already
            # released or been displaced on another machine.
            if session.pending_bind is None:
                candidate = (
                    session.binding.member_token
                    if session.member_id == target_id
                    else secrets.token_urlsafe(32)
                )
                session.pending_bind = self._notices.start_bind(
                    self._record_profile(session.identity),
                    session.identity,
                    target_id,
                    candidate,
                )
            assert session.pending_bind is not None
            pending_id, token = session.pending_bind
            if pending_id != target_id:
                raise ClientError(
                    "conflict", "Reconcile the outstanding binding change first"
                )
            held = incumbent if force else None
            if (
                session.member_id == target_id
                and session.wake_connected
                and not connect_wake
            ):
                held = session
            body = {
                "harness_instance_id": session.identity[0],
                "session_key": session.identity[1],
                "member_token": token,
                "force": force,
                "connect_wake": connect_wake,
            }
            path = f"/members/{target_id}/bind"
            if owner:
                path = f"/account/members/{target_id}/bind"
                body.update(
                    owner_override=owner_override,
                    binding_pinned=self.is_static(session.identity),
                )
            try:
                if held is not None:
                    await self._hold(held)
                result = await self._upstream.request(
                    "POST", path, account, body=body, member_auth=False
                )
            except (ClientError, OSError, asyncio.CancelledError) as exc:
                if isinstance(exc, ClientError) and exc.code != "unavailable":
                    self._clear_intent(session, token)
                if held is not None:
                    await self._restore_after_rejection(held, sync_retirement, exc)
                raise
            epoch = result.get("binding_epoch")
            if result.get("member_id") != target_id or not is_integer(epoch, 1):
                raise unavailable()
            if incumbent is not None:
                # Inspect the incumbent token; never invent a displacement if
                # the Server reports an idempotent retry or a voluntary release.
                with suppress(ClientError, OSError):
                    await self._sync_displacement(incumbent, sync_retirement)
            if await self._recover_bind(session, epoch) is None:
                raise unavailable()
            return {**result, "wake_readiness": self.wake_readiness(session)}

    async def set_wake_connected(
        self, session: Session, connected: bool, sync_retirement: RetirementCheck
    ) -> dict:
        async with self._binding_changes, session.verification:
            await self.read_member(session, sync_retirement)
            self.require_binding(session)
            try:
                if not connected:
                    await self._hold(session)
                receipt = await self._upstream.request(
                    "POST",
                    "/members/me/wake",
                    session.binding.member_token,
                    body={"connected": connected},
                )
                if (
                    receipt.get("member_id") != session.member_id
                    or receipt.get("binding_epoch") != session.binding_epoch
                    or receipt.get("wake_connected") is not connected
                ):
                    raise unavailable()
            except (ClientError, OSError, asyncio.CancelledError) as exc:
                await self._restore_after_rejection(session, sync_retirement, exc)
                raise
            session.wake_connected = connected
            self._notices.save_session_member_binding(
                self._record_profile(session.identity),
                session.identity,
                member_id=session.member_id,
                member_token=session.binding.member_token,
                scope=session.scope,
                binding_epoch=session.binding_epoch,
                wake_connected=connected,
            )
            self._transition(session, "verified" if connected else "wake_changed")
            if connected:
                return {**receipt, "wake_readiness": self.wake_readiness(session)}
            return receipt

    @staticmethod
    def _retirement_receipt(profile):
        return {
            "member_id": profile["member_id"],
            "role_description": profile["role_description"],
            "retired": True,
        }

    def archive_session(self, session, receipt):
        if not (
            receipt.get("retired") is True
            and is_uuid(receipt.get("member_id"))
            and ROLE(receipt.get("role_description"))
        ):
            raise unavailable()
        if (
            session.member_id is not None
            and receipt["member_id"].lower() != session.member_id
        ):
            self.suspend_binding(session, inconsistent=True)
            raise self.member_changed_error()
        if session.retirement_generation is not None and (
            receipt.get("server_generation") != session.retirement_generation
        ):
            raise unavailable()
        identity = session.identity
        if identity not in self.retired:
            lease = self.leases.get(identity)
            harness = lease.kind if lease else identity[0]
            self.pending_retirements[identity] = session, receipt
            self.suspend_binding(session)
            if self._on_invalidate_binding is not None:
                self._on_invalidate_binding(session)
            self._notices.retire_session(
                self.state_profile, identity, session.scope, harness, receipt
            )
            del self.pending_retirements[identity]
            self.leases.pop(identity, None)
            self.retired[identity] = {
                **self._retirement_receipt(receipt),
                "scope": session.scope,
                "harness": harness,
                "owner_id": session.owner_id,
            }
            active = self.sessions.pop(identity, None)
            if active is not None and self._stop_session is not None:
                self._stop_session(active)
        return self._retirement_receipt(receipt)

    def begin_retirement(self, session: Session, generation: str) -> None:
        association = self._notices.begin_retirement(
            session.scope, session.member_id, generation
        )
        if association != (session.member_id, session.owner_id, generation):
            raise unavailable()
        session.retirement_generation = generation
        self.suspend_binding(session)
        if self._on_invalidate_rooms is not None:
            self._on_invalidate_rooms(session, None)

    @asynccontextmanager
    async def _release_lock(self, identity: tuple[str, str]):
        """Serialize one session's release attempts and approvals, and nothing else."""
        entry = self._release_locks.setdefault(identity, [asyncio.Lock(), 0])
        entry[1] += 1
        try:
            async with entry[0]:
                yield
        finally:
            entry[1] -= 1
            if not entry[1]:
                del self._release_locks[identity]

    def _owed_release(self, identity: tuple[str, str]) -> dict | None:
        return next(
            (
                row
                for row in self._notices.sessions_owing_release()
                if (row["harness_instance_id"], row["session_key"]) == identity
            ),
            None,
        )

    async def decide_session(self, identity: tuple[str, str], state: str) -> dict:
        if identity[0] not in self._install_harnesses:
            raise ClientError("not_found", "Unknown session")
        if state == "approved":
            # An approval waits only for a release attempt in flight for this
            # session, so it restores the session as the Server left it.
            async with self._release_lock(identity):
                owed = self._owed_release(identity)
                profile = self._record_profile(identity)
                saved = self._notices.session_member_binding(profile, identity)
                recorded = (
                    self._recorded_binding(saved, owed["sent"])
                    if owed is not None and owed["sent"] is not None
                    else None
                )
                if recorded == "same":
                    # A release request of unknown outcome may still land. It is
                    # carried through, so the session is restored unbound now.
                    assert owed is not None
                    member_id, epoch = owed["sent"]
                    self._notices.save_session_member_binding(
                        profile,
                        identity,
                        member_id=member_id,
                        member_token=saved["member_token"] if saved else owed["member_token"],
                        scope=self._release_scope(owed, saved, member_id),
                        binding_epoch=epoch,
                        wake_connected=False,
                        state="unbound",
                    )
                result = self._decide_session(identity, state)
                if recorded == "superseded":
                    # The session has bound again since: that request is void.
                    self._notices.release_answered(identity)
                self._refused_since.pop(identity, None)
                session = self.sessions.get(identity)
                if session is not None and session.unbound:
                    result["binding"] = "unbound"
                self._release_owed.set()
                return result
        # The decision answers from local state alone: it makes no Server request
        # and waits for none. The worker makes the release.
        result = self._decide_session(identity, state)
        self._refused_since.pop(identity, None)
        release = "pending"
        if self._holds_no_binding(identity):
            self._notices.settle_session_release(
                self._record_profile(identity), identity, None
            )
            release = "none"
        self._release_owed.set()
        return {**result, "server_release": release}

    def _holds_no_binding(self, identity: tuple[str, str]) -> bool:
        """Whether local records already show the Server holds nothing for the session."""
        profile = self._record_profile(identity)
        saved = self._notices.session_member_binding(profile, identity)
        owed = self._owed_release(identity)
        if owed is not None and owed["sent"] is not None:
            return False  # A release request of unknown outcome is not a settled one.
        return identity in self.retired or (
            saved is not None
            and saved["state"] != "bound"
            and self._notices.pending_bind(profile, identity) is None
        )

    @staticmethod
    def _recorded_binding(saved: dict | None, sent: tuple[str, int]) -> str:
        """How the session's recorded binding relates to an unanswered release request.

        The request names one member at one epoch and concerns nothing else
        (mcp-client-v1.md#session-attachment). ``same``: the session's binding is
        still the one it names. ``superseded``: the session is bound to another
        member or at a later epoch, which the Server allows only once the named
        binding is gone, so the request is void. ``detached``: the session is
        recorded as holding no confirmed binding.
        """
        member_id, epoch = sent
        if saved is None:
            return "same"
        if saved["state"] != "bound" or saved["member_id"] is None:
            return "detached"
        if saved["member_id"] != member_id.lower() or saved["binding_epoch"] > epoch:
            return "superseded"
        return "same"

    def _supersede_release_record(
        self, identity: tuple[str, str], member_id: str, epoch: object
    ) -> None:
        """Void an unanswered release request once the Server confirms a newer binding."""
        owed = self._owed_release(identity)
        if owed is None or owed["sent"] is None:
            return
        named, named_epoch = owed["sent"]
        if named.lower() != member_id or (is_integer(epoch, 1) and epoch > named_epoch):
            self._notices.release_answered(identity)

    def pending_release(self, identity: tuple[str, str]) -> bool:
        return self._owed_release(identity) is not None

    def explain_conflict(self, session: Session, error: ClientError) -> ClientError:
        """Say why the Server refuses a connect or enrollment while a release is owed."""
        if error.code != "conflict" or not self.pending_release(session.identity):
            return error
        return ClientError(
            "conflict",
            "A release of this session's previous member binding is still pending on "
            "the TeamUp Server and is retried automatically. Try again shortly; "
            "teamup_binding_status shows server_release while it is pending",
        )

    def _release_scope(self, owed: dict, saved: dict | None, member_id: str) -> str:
        return self._notices.canonical_member_scope(
            self.state_profile,
            member_id,
            saved["scope"]
            if saved is not None and saved.get("scope")
            else binding_scope(self.state_profile, self._session_binding(owed)),
        )

    def _decide_session(self, identity: tuple[str, str], state: str) -> dict:
        session = self.sessions.get(identity)
        if (
            state == "rejected"
            and session is not None
            and self._on_invalidate_binding is not None
        ):
            self._on_invalidate_binding(session)
        # A rejection records the owed Server release with the decision, and an
        # approval cancels it, in the same local transaction.
        if not self._notices.decide_session(*identity, state):
            raise ClientError("not_found", "Unknown session")
        if state == "approved" and session is None:
            row = self._notices.session(*identity)
            self._add_session(
                self._session_binding(row),
                self._notices.session_member_binding(self.state_profile, identity),
            )
        elif state == "rejected":
            self.leases.pop(identity, None)
            self._notices.delete_session_lease(*identity)
            active = self.sessions.pop(identity, None)
            if active is not None and self._stop_session is not None:
                self._stop_session(active)
        return {"state": state}

    async def release_rejected(self, identity: tuple[str, str]) -> str:
        """Release the member binding a rejected session's credential still holds.

        The Client owns the rejection and the Server owns the binding, so this
        uses the Server's owner release route and works only from durable state:
        it runs the same way after the decision, on a retry and after a restart
        (mcp-client-v1.md#session-attachment). Returns ``released``, ``none``
        when the Server holds nothing for the session, or ``pending``.
        """
        # A bind that began before the rejection finishes first, so its candidate
        # credential is seen below. No bind can begin for a rejected session, and
        # the lock is not held while this attempt waits for the Server.
        async with self._binding_changes:
            pass
        async with self._release_lock(identity):
            try:
                async with asyncio.timeout(REJECTED_RELEASE_ATTEMPT_SECONDS):
                    return await self._release_rejected(identity)
            except TimeoutError:
                return "pending"  # A request that was sent stays recorded as sent.

    async def _request_release(
        self, identity: tuple[str, str], member_id: str, epoch: int
    ) -> dict | str:
        """Ask the Server for one release. Returns its receipt, or what its answer means.

        ``gone``: the member is unbound or retired. ``changed``: it is bound at
        another epoch. ``foreign``: it is not this account's. ``kept``: refused for now. ``unknown``: no
        answer, so the request may still land; it stays recorded and is repeated
        for the same member and epoch.
        """
        self._notices.mark_release_sent(identity, member_id, epoch)
        try:
            receipt = await self._upstream.request(
                "POST",
                f"/account/members/{member_id}/release",
                self.account_token,
                member_auth=False,
                body={"binding_epoch": epoch, "owner_override": False},
            )
        except ClientError as exc:
            if exc.code in {"unavailable", "outcome_unknown", "not_sent"}:
                return "unknown"
            self._notices.release_answered(identity)
            if exc.code in {"binding_unbound", "member_retired"}:
                return "gone"
            if exc.code == "binding_changed":
                return "changed"  # The binding at that epoch is no more.
            if exc.code == "not_found":
                return "foreign"  # Not this account's member: it never succeeds.
            # A cooldown or a refused account token: the Server answered, and the
            # release is still owed.
            return "kept"
        new_epoch = receipt.get("binding_epoch")
        if (
            receipt.get("member_id") != member_id
            or receipt.get("released") is not True
            or not is_integer(new_epoch, 1)
        ):
            return "unknown"
        return receipt

    async def _release_rejected(self, identity: tuple[str, str]) -> str:
        owed = self._owed_release(identity)
        if owed is None:
            return "none"  # Approved again, or already settled.
        released = False
        if owed["sent"] is not None:
            answered = await self._repeat_release(identity, owed)
            if answered is None:
                return "pending"
            released = answered
            owed = self._owed_release(identity)
        if owed is not None and owed["state"] != "rejected":
            # An approved session without a request record owes nothing.
            self._notices.drop_release(identity)
            owed = None
        if owed is None:
            return "released" if released else "none"
        answer = await self._release_current(identity, owed)
        return "released" if released and answer == "none" else answer

    async def _repeat_release(self, identity: tuple[str, str], owed: dict) -> bool | None:
        """Bring an unanswered release request to an answer.

        The record concerns that one request, for one member at one epoch, and
        never the session's current binding. Returns None while the request may
        still land, else whether the repeat itself released the binding.
        """
        profile = self._record_profile(identity)
        saved = self._notices.session_member_binding(profile, identity)
        member_id, epoch = owed["sent"]
        recorded = self._recorded_binding(saved, owed["sent"])
        if recorded == "superseded":
            self._notices.release_answered(identity)
            return False
        if self.account_token is None:
            return None
        # Repeating it for the same member and epoch gives both requests the same
        # fate, and can never release a binding this session made afterwards.
        answer = await self._request_release(identity, member_id, epoch)
        if answer == "unknown":
            return None
        if answer == "kept":
            # Refused for now (a cooldown, an account token), so the earlier
            # request could still succeed when it lands: it stays recorded.
            self._notices.mark_release_sent(identity, member_id, epoch)
            return None
        self._notices.release_answered(identity)
        if answer != "foreign" and recorded == "same" and owed["state"] == "rejected":
            # The binding that request named is gone, and it is the one this
            # session is recorded with: a later approval restores it unbound.
            new_epoch = answer["binding_epoch"] if isinstance(answer, dict) else epoch
            scope = self._release_scope(owed, saved, member_id)
            self._notices.save_session_member_binding(
                profile,
                identity,
                member_id=member_id,
                member_token=saved["member_token"] if saved else owed["member_token"],
                scope=scope,
                binding_epoch=new_epoch,
                wake_connected=False,
                state="unbound",
            )
            if isinstance(answer, dict):
                self._emit(
                    BindingTransition("released", member_id.lower(), scope, new_epoch, identity)
                )
        return isinstance(answer, dict)

    async def _release_current(self, identity: tuple[str, str], owed: dict) -> str:
        """Release what the Server says the rejected session's credentials hold now."""
        profile = self._record_profile(identity)
        saved = self._notices.session_member_binding(profile, identity)
        token = saved["member_token"] if saved is not None else owed["member_token"]
        intent = self._notices.pending_bind(profile, identity)
        if self._holds_no_binding(identity):
            self._notices.settle_session_release(profile, identity, token)
            return "none"
        if self.account_token is None:
            return "pending"  # Only a signed-in account may release a binding.
        released = None
        # An interrupted bind may have left its candidate credential bound.
        for credential in dict.fromkeys(
            ([intent[1]] if intent is not None else []) + [token]
        ):
            try:
                # The member and the epoch to release are the Server's own answer
                # for this credential, never a local record: its epoch check then
                # refuses a binding that changed hands after this read.
                member = await self._upstream.request(
                    "GET", "/members/me", credential, query={"include_binding": "true"}
                )
            except ClientError as exc:
                if exc.code == "not_registered":
                    continue  # Confirmed below before it counts as "nothing bound".
                return "pending"
            self._refused_since.pop(identity, None)
            member_id, epoch = member.get("member_id"), member.get("binding_epoch")
            if not (isinstance(member_id, str) and is_uuid(member_id)) or not is_integer(epoch, 1):
                return "pending"
            answer = await self._request_release(identity, member_id, epoch)
            if answer == "gone":
                continue
            if not isinstance(answer, dict):
                return "pending"
            self._notices.release_answered(identity)
            released = (member_id.lower(), answer["binding_epoch"], credential)
        if released is not None:
            member_id, new_epoch, credential = released
            return self._settle_released(
                owed, saved if credential == token else None, credential, member_id, new_epoch
            )
        try:
            # A disabled account makes the Server refuse its members' credentials
            # too. Asked after those refusals, an accepted account token shows they
            # meant "no member is bound by this credential".
            await console_account_owner(self._upstream.request, self.account_token)
        except ClientError:
            return "pending"
        # An enrollment or bind this Client gave up on can still reach the Server
        # and bind a credential that is refused now, so one refusal settles nothing.
        since = self._refused_since.get(identity)
        if since is None:
            self._refused_since[identity] = monotonic()
            return "pending"
        if monotonic() - since < REJECTED_RELEASE_QUIET_SECONDS:
            return "pending"
        del self._refused_since[identity]
        self._notices.settle_session_release(profile, identity, token)
        return "none"

    def _settle_released(
        self, owed: dict, saved: dict | None, credential: str, member_id: str, epoch: int
    ) -> str:
        identity = (owed["harness_instance_id"], owed["session_key"])
        scope = self._notices.canonical_member_scope(
            self.state_profile,
            member_id,
            saved["scope"]
            if saved is not None and saved.get("scope")
            else binding_scope(
                self.state_profile,
                replace(self._session_binding(owed), member_token=credential),
            ),
        )
        self._refused_since.pop(identity, None)
        if self._notices.settle_session_release(
            self._record_profile(identity), identity, credential, (member_id, scope, epoch)
        ):
            self._emit(BindingTransition("released", member_id, scope, epoch, identity))
        return "released"

    async def release_rejected_sessions(self) -> None:
        """Retry every owed release until the Server has none left to make."""
        delay = REJECTED_RELEASE_RETRY_SECONDS
        while True:
            await self._release_owed.wait()
            self._release_owed.clear()
            owed = False
            try:
                for row in self._notices.sessions_owing_release():
                    identity = (row["harness_instance_id"], row["session_key"])
                    if identity[0] not in self._install_harnesses:
                        continue
                    try:
                        owed = await self.release_rejected(identity) == "pending" or owed
                    except (ClientError, OSError, sqlite3.Error):
                        owed = True
            except Exception as error:  # noqa: BLE001 - the worker outlives a defect in one pass
                # The type only: an error text may quote a request.
                logging.getLogger(__name__).error(
                    "Releasing rejected sessions failed (%s); retrying", type(error).__name__
                )
                owed = True
            if not owed:
                delay = REJECTED_RELEASE_RETRY_SECONDS
                continue
            with suppress(TimeoutError):
                # A new rejection is attempted at once instead of after the backoff.
                await asyncio.wait_for(self._release_owed.wait(), delay)
            delay = min(delay * 2, REJECTED_RELEASE_RETRY_LIMIT_SECONDS)
            self._release_owed.set()

    def set_wake_permissions(self, identity: tuple[str, str], rooms, senders) -> dict:
        session = self.sessions.get(identity)
        if session is None:
            raise ClientError("not_found", "Unknown or unapproved session")
        self.require_approved(session)
        if rooms and not self.wake_supported(session):
            raise ClientError(
                "wake_unsupported",
                "This session has no identified, configured wake driver; notifications remain available through teamup_notifications",
            )
        self._notices.set_wake(
            *identity,
            rooms,
            senders,
            server_url=self.state_profile,
            member_id=session.member_id,
        )
        if session.member_id is not None:
            self._notices.mark_owner_wake_change(
                self.state_profile, session.member_id, session.scope
            )
        self._transition(session, "wake_changed")
        return {"rooms": sorted(rooms), "senders": sorted(senders)}

    def grant_room_wake(self, identity: tuple[str, str], room_id: str, event_id: int) -> bool:
        """Grant one room on a room-responsibility event (mcp-client-v1.md#automatic-room-wake-grants).

        Uses the owner grant's store and its capability rule; never touches the wake flag.
        """
        session = self.sessions.get(identity)
        if (
            session is None
            or session.member_id is None
            or self.suspended(session)
            or session.unbound
            or session.displaced_info is not None
            or session.inconsistent
            or not session.identity_ready.is_set()
            or not self.wake_supported(session)
        ):
            return False
        try:
            self.require_approved(session)
        except ClientError:
            return False
        changed = self._notices.grant_room_wake(
            self.state_profile,
            session.member_id,
            room_id,
            event_id,
        )
        if changed:
            self._transition(session, "wake_changed")
        return changed

    def set_dm_wake_permissions(
        self, session: Session, senders: list[str], *, all_senders: bool = False
    ) -> dict:
        self.require_approved(session)
        if (
            type(all_senders) is not bool or not isinstance(senders, list)
            or len(senders) > 100 or (all_senders and senders)
            or not all(is_uuid(sender) for sender in senders)
        ):
            raise ClientError("invalid_request", "Invalid DM sender policy")
        if session.displaced_info is not None:
            raise self.displaced_error(session.displaced_info)
        if session.unbound:
            raise self.unbound_error()
        if session.inconsistent:
            raise self.member_changed_error()
        if session.pending_bind is not None or session.reconcile_hold:
            raise unavailable()
        senders = sorted({sender.lower() for sender in senders})
        self._notices.set_dm_wake_senders(session.scope, ["*"] if all_senders else senders)
        session.notices_changed.set()
        session.harness_changed.set()
        if all_senders:
            return {"senders": [], "all_senders": True}
        return {"senders": senders}

    # Console Helpers -------------------------------------------------------

    @staticmethod
    def console_id(identity: tuple[str, str]) -> str:
        return hashlib.sha256(json.dumps(identity).encode()).hexdigest()

    def console_session(self, session_id: str) -> Session | None:
        return next(
            (
                session
                for identity, session in self.sessions.items()
                if self.console_id(identity) == session_id
            ),
            None,
        )

    def binding_snapshot(self, session: Session) -> ConfirmedBinding:
        assert session.member_id is not None
        return ConfirmedBinding(
            self.console_id(session.identity),
            session.member_id,
            session.binding.member_token,
            session.scope,
            session.revision,
            self.server_profile,
            session.owner_id or session.scope,
        )

    def console_sessions(self) -> tuple[ConsoleSession, ...]:
        return tuple(
            ConsoleSession(
                self.console_id(identity),
                self.leases[identity].kind if identity in self.leases else identity[0],
                identity[1],
                session.binding.member_token,
                session.revision,
                session.member_id,
            )
            for identity, session in sorted(self.sessions.items())
            if session.identity_ready.is_set()
            and not self.suspended(session)
            and not session.unbound
            and session.displaced_info is None
        )
