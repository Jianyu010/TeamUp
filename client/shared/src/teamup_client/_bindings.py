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
from collections import Counter
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from functools import partial
from time import monotonic

from . import _joining
from ._binding_types import (
    BindingTransition,
    ConfirmedBinding,
    DisplacedNotice,
    Lease,
    TransitionListener,
    WakeTarget,
)
from ._config import Binding, ConfigError, owner_key, server_origin, ticket_grant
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
from ._server_address import names_personal, rooms_profile, server_address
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
# How long calls repeat the Server's refusal of a kept credential instead of asking again.
REFUSAL_REPEAT_SECONDS = 30
REJECTED_RELEASE_RETRY_LIMIT_SECONDS = 60
# A credential the Server refuses may still be bound by a request this Client gave
# up on. Refusals settle the owed release only across this quiet period: four
# times the longest wait for a Server answer (SERVER_READ_SECONDS on Windows).
REJECTED_RELEASE_QUIET_SECONDS = 120
SESSION_KEY = partial(is_string, limit=128)
TOKEN = partial(is_string, limit=4096)
ROLE = partial(is_string, limit=200)
# Where the adapter's session ID came from (member-origin.md#the-value-between-adapter-and-client).
ID_SOURCES = frozenset({"call", "launch"})


def valid_session(value):
    return (
        value is None
        or isinstance(value, dict)
        and {"id", "kind"} <= value.keys() <= {"id", "kind", "id_source", "helper"}
        and ("helper" not in value or value["helper"] is True and value["kind"] == "codex")
        and SESSION_KEY(value["id"])
        and isinstance(value["kind"], str) and value["kind"] in HARNESS_KINDS
        and ("id_source" not in value or isinstance(value["id_source"], str) and value["id_source"] in ID_SOURCES)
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
    # The stored credential belongs to another Server address, so it is not here (#854).
    withheld: bool = False
    # The member belongs to another account, which alone can record whether it is pinned.
    pin_refused: bool = False
    unpinned: bool = False
    message_approval: str | None = None
    # The Server's bare 401 for a credential that can still work elsewhere: since when, and
    # the last one's time and error, which other calls repeat for a while.
    refused_since: str | None = None
    last_refusal: tuple[float, ClientError] | None = field(default=None, repr=False)

    @property
    def identity(self) -> tuple[str, str]:
        return self.binding.harness_instance_id, self.binding.session_key


@dataclass(frozen=True)
class Verdict:
    """What may be done about a session's credentials at this address."""

    theirs: frozenset[str]  # They work for another owner's member and stay in use.
    refused: dict[str, frozenset[str]]  # They can still work, with their recorded members.
    retired: tuple[str, str, str] | None  # Nothing works: archive this member, name and scope.
    unknown: frozenset[str] = frozenset()  # Refused, but never had a member here. It stays in use.


def _stored_credentials(notices):
    return [BindingManager._session_binding(row) for row in notices.sessions()]


def server_moved(notices, config, source: str | None) -> dict:
    """The owner's statement that ``source`` and the configured address are one Server."""
    address = server_address(config)
    others = notices.known_servers() - {address.key}
    sessions = _stored_credentials(notices)
    if source is None:
        return {
            "server": address.label,
            "other_addresses": [
                {"address": other, "label": notices.server_label(other)} for other in sorted(others)
            ],
        }
    if source not in others:
        named = [other for other in others if notices.server_label(other) == source]
        if len(named) == 1:
            source = named[0]
        elif not named:
            with suppress(ConfigError):
                source = server_origin(source)
            # An earlier Client may have used an address without naming it in the store.
            if source == address.key or source not in others and not any(
                notices.credential_belongs(binding, source)
                for binding in (*sessions, *config.bindings)
            ):
                raise ConfigError(
                    "This Client has no records of that Server address. "
                    "Run the command without --from to list the addresses it knows."
                )
        else:
            raise ConfigError("Several addresses have that label. Pass the address instead.")
    if names_personal(notices.server_label(source)) != names_personal(address.label):
        raise ConfigError(
            "A personal Server and a shared one are never the same Server. Nothing was moved."
        )
    moved = notices.move_server(source, address, sessions, config.bindings)
    return {
        "server": address.label, "from": notices.server_label(source) or source,
        "sessions": moved,
    }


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
        worker_history: Callable[[], set[tuple[str, str]] | None] | None = None,
    ):
        self.server_url = config.server_url
        self.server_label = server_address(config).label
        self.personal = getattr(config, "personal_server", None) is not None
        self.secure_private = getattr(config, "secure_private", True) is True
        self._signed_in_console = signed_in_console and config.account_token is not None
        self.account_token = config.account_token
        self._profile_path = getattr(config, "profile_path", None)
        self._has_app = signed_in_console
        self._account_verification = asyncio.Lock()
        self._account_verified = False
        self.account_owner: str | None = None
        self._saved_token_owner: tuple[str | None, str | None] | None = None
        self.registration_token = config.account_token or config.enrollment_key
        self.owner_key = owner_key(config)
        address = server_address(config)
        self.server_profile = rooms_profile(config)
        self.state_profile = address.key
        self._server_aliases = notices.start_at(
            address, [*_stored_credentials(notices), *config.bindings]
        )
        self._upstream = upstream
        self._notices = notices
        self._dsh_state = getattr(config, "dsh_state", None)
        self._dsh_connect = dsh_connect
        self._dsh_state_reader = dsh_state_reader
        self._notifier = notifier
        self._drivers = drivers
        self._workers = drivers.get("managed-worker")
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
        # Counts each session's decisions, so a release attempt can tell that the
        # owner decided again while it waited. In memory: an attempt ends with the
        # process, so no attempt ever compares against a count from an earlier run.
        self._decisions: dict[tuple[str, str], int] = {}
        # When the Server first refused every credential of a rejected session.
        self._refused_since: dict[tuple[str, str], float] = {}
        # Credentials that this process generated and no Server accepted. Never stored: another
        # version of the Client can use the store in between and record nothing (#854).
        self._never_sent: set[str] = set()
        self._release_owed.set()
        self._read_history = worker_history
        self._history_imported = False
        self._history_warned = False
        self._journal_basename = getattr(getattr(config, "socket_path", None), "name", "client")
        if worker_history is not None:
            self.worker_history_available()
        if self._workers is not None:
            notices.reserve_worker_installation(self._workers.install_id)

        if any(
            getattr(item, "explicit_false", False)
            and self._admission_reservation(item.harness_instance_id) is False
            for item in config.installs
        ):
            logging.getLogger(__name__).warning(
                "auto_approve: false no longer holds back new chats. Signed-in chats join automatically. "
                "To remove one, run teamup-client sessions --config PATH reject HARNESS_INSTANCE_ID SESSION_ID"
            )
        saved_bindings = notices.session_member_bindings(self.state_profile)
        for binding in config.bindings:
            identity = (binding.harness_instance_id, binding.session_key)
            if identity not in self.retired:
                saved = notices.session_member_binding(
                    self._record_profile(identity), identity
                )
                self._add_session(binding, saved)
        pending_sessions = set()
        removed = []
        for row in notices.sessions():
            identity = (row["harness_instance_id"], row["session_key"])
            if identity in self.retired:
                continue
            if identity[0] not in self._install_harnesses:
                # A row a static binding now names is left alone: the records
                # under that identity are the static binding's.
                if row["state"] == "approved" and not self.is_static(identity):
                    removed.append(
                        self._load_session(
                            self._session_binding(row), saved_bindings.get(identity)
                        )
                    )
                continue
            if row["state"] == "approved":
                self._add_session(
                    self._session_binding(row), saved_bindings.get(identity)
                )
            elif row["state"] == "pending":
                pending_sessions.add(identity)
        self._end_removed_approvals(removed)
        if withheld := sum(session.withheld for session in self.sessions.values()):
            logging.getLogger(__name__).warning(
                "%d agent session(s) hold a credential for another Server address, so it is "
                "not sent to this one. If this is the same Server at a new address, stop the "
                "Client and run teamup-client server-moved, or free single sessions with "
                "teamup-client sessions release.",
                withheld,
            )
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

    def _new_credential(self) -> str:
        self._never_sent.add(token := secrets.token_urlsafe(32))
        return token

    def _record_profile(self, identity: tuple[str, str]) -> str:
        return self._static_record_profiles.get(identity, self.state_profile)

    def _own_credential(self, binding: Binding) -> str | None:
        """The session's own credential, or None when it belongs to another address."""
        identity = (binding.harness_instance_id, binding.session_key)
        return self._notices.use_credential(
            binding,
            self.state_profile,
            aliases=self._server_aliases,
            configured=self.is_static(identity),
        )

    def _load_session(self, binding: Binding, saved: dict | None = None) -> Session:
        session = self._read_session(binding, saved)
        session.refused_since = self._notices.refused_since(
            session.binding.member_token, self.state_profile
        )
        return session

    def _read_session(self, binding: Binding, saved: dict | None = None) -> Session:
        """The session as the Client's records have it, without putting it in use."""
        withheld = False
        if saved is not None and saved.get("member_token"):
            # A credential made to join this Server that no Server ever confirmed: the
            # session is still withheld, and its next registration uses it again.
            withheld = (
                saved["state"] == "bound"
                and not self._notices.binding_confirmed(saved)
                and self._own_credential(binding) is None
            )
            binding = Binding(
                binding_key=binding.binding_key,
                member_token=saved["member_token"],
                harness_instance_id=binding.harness_instance_id,
                session_key=binding.session_key,
                codex_install=binding.codex_install,
                harness=binding.harness,
            )
        elif self._own_credential(binding) is None:
            # The session never holds the stored credential, so nothing can send it.
            withheld = True
            binding = replace(binding, member_token=self._new_credential())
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
        unbound = withheld
        displaced_info = None
        epoch = 1
        wake_connected = not withheld
        if saved is not None:
            epoch = int(saved.get("binding_epoch") or 1)
            wake_connected = not withheld and bool(saved.get("wake_connected", True))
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
        self.revision += 1
        return Session(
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
            withheld=withheld,
        )

    def _add_session(self, binding: Binding, saved: dict | None = None) -> Session:
        session = self._load_session(binding, saved)
        if session.member_id is not None:
            session.scope = self._notices.canonical_member_scope(
                self.state_profile, session.member_id, session.scope
            )
        if (
            session.member_id is None
            and not session.unbound
            and session.pending_bind is None
            and session.displaced_info is None
            and not self._signed_in_console
        ):
            session.identity_ready.set()
        session.message_approval = self._static_record_profiles.get(session.identity)
        if session.message_approval is None:
            session.message_approval = self._notices.message_approval(session.identity, create=True)
        self.sessions[session.identity] = session
        if (
            self._watching
            and not session.unbound
            and session.displaced_info is None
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
    def retired_place_error(unknown: bool = False) -> ClientError:
        return ClientError(
            "member_retired",
            "This session's TeamUp member was retired, and the Server does not let the session "
            "join again. " + (
                "If the wrong Server answered, waiting or correcting the address is enough. "
                "Otherwise use a new session." if unknown else "Use a new session."
            ),
        )

    @staticmethod
    def retirement_pending_error() -> ClientError:
        return ClientError(
            "retirement_pending",
            "This TeamUp identity is awaiting retirement confirmation",
        )

    @staticmethod
    def member_changed_error() -> ClientError:
        return ClientError(
            "member_identity_changed",
            "The approved TeamUp member has changed: the Server does not confirm this session's "
            "member. If the wrong Server answered, waiting or correcting the address is enough. "
            "Otherwise stop and ask the owner to release the session with teamup-client sessions "
            "release, or to use a new session.",
        )

    def _release_way(self, session: Session) -> str:
        command = (
            f"teamup-client sessions --config <path> release {session.identity[0]} "
            f"{session.identity[1]}"
        )
        if self.account_token is not None:
            return f"ask the owner to release it with: {command}"
        return (
            "ask the owner, who first has to sign in with the account that holds it, to release "
            f"it with: {command}. No account holds a member registered with the enrollment key; "
            "then use a new session"
        )

    def held_error(self, session: Session) -> ClientError:
        """The Server holds this session's place under a credential that is not in use here."""
        return ClientError(
            "conflict",
            "This Server already holds a binding for this session under another credential. Stop "
            f"and {self._release_way(session)}. After a release, connect to the member that the "
            "command names, or register. If the Server only has a new address and many agents are "
            "affected, the owner can stop the Client and run teamup-client server-moved first.",
        )

    def refused_error(self, session: Session) -> ClientError:
        """A credential that can still work is in the way, and only a person may end it."""
        return ClientError(
            "conflict",
            "The Server at the configured address does not accept this session's TeamUp credential "
            "and does not say that it has ended, so the Client keeps it: if the wrong Server "
            "answered, waiting or correcting the address is enough; otherwise stop and "
            f"{self._release_way(session)}.",
        )

    def unsettled_error(self, session: Session) -> ClientError:
        return ClientError(
            "conflict",
            "An earlier connection of this session to a member got no answer. Repeat it with the "
            f"same member, or {self._release_way(session)}.",
        )

    @staticmethod
    def loss_error(working: bool) -> ClientError:
        return ClientError(
            "confirmation_required",
            (
                "This session's credential still works, but for a member of another account or of "
                "the enrollment key. " if working else
                "The Server does not accept this session's credential, and does not say that it "
                "has ended. It may be the wrong Server. "
            ) + "Nothing was changed. The release would delete the credential on this computer. If "
            "its member was registered with the enrollment key, there is no way back to it; "
            "otherwise only its own account can connect to it again. To go on, repeat the "
            "command with --discard-credential.",
        )

    @staticmethod
    def other_account_error() -> ClientError:
        return ClientError(
            "not_found",
            "This session's credential still works, but not for a member of the signed-in account, "
            "so it belongs to another account or to the enrollment key. Nothing was changed. To "
            "release it, sign in with the account it was registered with. A member registered with "
            "the enrollment key keeps working and cannot be released by an account.",
        )

    @staticmethod
    def unbound_error(session: Session) -> ClientError:
        if session.withheld:
            # Only a static binding has a key of its own, and it cannot register anew.
            join = (
                "a static binding needs its owner to join this Server"
                if session.binding.binding_key
                else "to join this Server as a new member, call teamup_register"
            )
            return ClientError(
                "binding_unbound",
                "This session's TeamUp credential belongs to another Server address, so the "
                f"Client did not send it to this one; {join}. If this is the same Server at a "
                "new address, stop and ask the owner to run teamup-client sessions release for "
                "this session, or teamup-client server-moved for all of them with the Client "
                "stopped.",
            )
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
            raise self.unbound_error(session)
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

    async def console_account_owner(self) -> str | None:
        """The account of this Console: the signed-in one, or that of a saved token."""
        if self._signed_in_console:
            return await self.verify_account()
        if self._saved_token_owner is None or self._saved_token_owner[0] != self.account_token:
            token = self.account_token
            self._saved_token_owner = (token, await self.verify_console_account())
        return self._saved_token_owner[1]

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
            raise self.unbound_error(session)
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
        self._notices.remember_label(session.scope, member_id, profile)
        self._notices.sync_member_wake_permission(
            self.state_profile, member_id, *session.identity
        )
        session.unpinned = profile.get("binding_pinned") is False and is_integer(profile.get("binding_epoch"), 1)
        if is_integer(profile.get("binding_epoch"), 1):
            session.binding_epoch = int(profile["binding_epoch"])
        if isinstance(profile.get("wake_connected"), bool):
            session.wake_connected = profile["wake_connected"]
        session.unbound = False
        session.displaced_info = None
        session.last_refusal = None
        if session.refused_since is not None:
            self._notices.mark_refused(session.binding.member_token, self.state_profile, None)
            session.refused_since = None
        if session.inconsistent:
            if self._on_invalidate_binding is not None:
                self._on_invalidate_binding(session)
            session.inconsistent = False
        if not session.identity_ready.is_set():
            session.notices_changed.set()
            session.harness_changed.set()
        # Headless enrollment may initially know only the member scope.
        # Carry its proof forward only for the very same verified member.
        if session.owner_id and self.owner_key and (
            self.account_owner == session.owner_id
            or (member_id, session.scope) in self.message_owner_scopes()
        ):
            self._remember_message_owner(session)
        session.identity_ready.set()
        session.presence_ready.set()
        return profile

    async def _sync_displacement(
        self, session: Session, sync_retirement: RetirementCheck
    ) -> ClientError | None:
        if await sync_retirement(session):
            return self.retired_error()
        return await self.reconcile_displacement(session)

    async def learn_end(self, session: Session, sync_retirement: RetirementCheck) -> None:
        """Record what the Server says about a credential that it stopped accepting."""
        async with session.verification:
            # A check that ran in between has settled it, and a pending bind is recovered first.
            if not session.identity_ready.is_set() and session.pending_bind is None:
                await self._sync_displacement(session, sync_retirement)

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
            return self.unbound_error(session)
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
            return self.unbound_error(session)
        self._apply_local_displacement(session, info)
        assert session.displaced_info is not None
        return self.displaced_error(session.displaced_info)

    def _detach(
        self,
        session: Session,
        member_id: str | None,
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
        *,
        ask: bool = True,
    ) -> dict:
        self.require_approved(session)
        if not ask and self._refused_lately(session):
            assert session.last_refusal is not None
            raise ClientError(session.last_refusal[1].code, session.last_refusal[1].message)
        if session.pending_bind is not None:
            recovered = await self._recover_bind(session)
            if recovered is not None:
                return recovered
        if session.displaced_info is not None:
            raise self.displaced_error(session.displaced_info)
        if session.unbound:
            raise self.unbound_error(session)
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
                error = exc
                if session.member_id is not None:
                    self.suspend_binding(session, inconsistent=True)
                    error = self.member_changed_error()
                if self._confirmed_members(session, binding.member_token):
                    self._mark_refused(session, error)
                if error is not exc:
                    raise error from None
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
            and not session.pin_refused
        ):
            # An upgraded Server pins unknown legacy bindings until their original
            # authenticated Client confirms the original session and credential.
            await self._record_pin(session, profile)
        if session.reconcile_hold:
            session.reconcile_hold = False
            self._transition(session, "verified")
        return confirmed

    def _mark_refused(self, session: Session, error: ClientError) -> None:
        session.last_refusal = monotonic(), error
        if session.refused_since is None:
            session.refused_since = datetime.now(UTC).isoformat(timespec="seconds")
            self._notices.mark_refused(
                session.binding.member_token, self.state_profile, session.refused_since
            )

    async def _record_pin(self, session, profile) -> None:
        binding, theirs = session.binding, False
        if profile.get("owner_id") is not None:
            with suppress(ClientError):  # Then the Server decides.
                owner = await self.verify_console_account()
                theirs = owner is not None and owner != profile["owner_id"]
        if not theirs:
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
                if exc.code == "unauthorized":
                    return
                if exc.code not in {"conflict", "normal_member_pinned"}:
                    raise
            else:
                return
        session.pin_refused = True
        logging.getLogger(__name__).warning(
            "Session %s %s could not record its pin. This can happen when the session "
            "works with a member of another account or a normal member cannot be pinned. "
            "Check the account and use a separate session for a normal member.",
            *session.identity,
        )

    async def verify_member(
        self,
        session: Session,
        sync_retirement: Callable[[Session], Awaitable[bool]],
        *,
        ask: bool = True,
    ) -> dict:
        """``ask=False`` repeats a refusal of the last seconds instead of asking again."""
        async with session.verification:
            try:
                return await self.read_member(session, sync_retirement, ask=ask)
            except (OSError, sqlite3.Error):
                self.require_approved(session)
                if session.member_id is not None and not session.inconsistent:
                    self.suspend_binding(session)
                raise

    async def verify_session_member(self, identity: tuple[str, str]) -> dict:
        session = self.sessions.get(identity)
        if session is None or self._sync_retirement is None:
            raise unavailable()
        return await self.verify_member(session, self._sync_retirement, ask=False)

    async def _join(self, session, params, check) -> dict:
        """Enroll. A withheld session stays withheld until a Server confirms its credential."""
        for again in (False, True):
            joining = session.withheld
            self.reset_unbound_session_for_enroll(session)
            verdict = held = None
            try:
                return await self._enroll(session, params)
            except BaseException as exc:
                code = exc.code if isinstance(exc, ClientError) else None
                if code in {"conflict", "member_retired"}:
                    if self.account_token is not None:
                        with suppress(ClientError, OSError):
                            held = await self._held_by_account(session, self.account_token)
                    with suppress(ClientError, OSError):
                        verdict = await self._judge(
                            session, held, place_retired=code == "member_retired"
                        )
                if verdict is not None and verdict.theirs:
                    # Another account's registration made it, and its answer was lost.
                    try:
                        return await self.read_member(session, check)
                    except ClientError as refused:
                        self._still_withheld(session, joining)
                        if refused.code != "member_identity_changed":
                            raise
                    raise self.other_account_error() from None
                if verdict is not None and (verdict.refused or verdict.unknown):
                    self._still_withheld(session, joining)
                    error = self.refused_error(session)
                    if code == "member_retired" and not verdict.refused:
                        error = self.retired_place_error(unknown=True)
                    self._mark_refused(session, error)
                    raise error from None
                if verdict is not None and verdict.retired is not None:
                    await self._archive(session, *verdict.retired)
                    raise self.retired_place_error() from None
                if verdict is None or self.is_static(session.identity):
                    self._still_withheld(session, joining)
                elif joining:
                    # It was never used or has ended, so the next attempt makes another.
                    self._notices.refuse_binding(
                        self._record_profile(session.identity), session.identity
                    )
                    session.binding = replace(
                        session.binding, member_token=self._new_credential()
                    )
                    self._still_withheld(session, joining)
                else:
                    self._detach(session, None, session.binding_epoch)
                if verdict is not None and code == "conflict" and held is None and not again:
                    continue  # Only this credential was refused, not the place.
                if code == "conflict":
                    raise self.held_error(session) from None
                if code == "member_retired":
                    raise self.retired_place_error() from None
                raise
        raise AssertionError("unreachable")

    @staticmethod
    def _still_withheld(session, joining) -> None:
        if joining:
            session.unbound = session.withheld = True
            session.wake_connected = False
            session.identity_ready.clear()

    async def _enroll(self, session, params) -> dict:
        self.require_approved(session)
        if session.pending_bind is not None:
            raise unavailable()
        if not self.registration_token:
            raise ClientError(
                "unauthorized", "Sign in to register this binding"
            )
        binding = session.binding
        if session.member_id is None and self._recorded_members(session, binding.member_token):
            # Confirmed under other settings for this Server. Another member would hide that one.
            verdict = await self._judge(session, None)
            if binding.member_token in verdict.refused:
                raise self.refused_error(session)
        owner_id = await self.verify_account()
        self.require_approved(session)
        body = {
            **params,
            "harness_instance_id": binding.harness_instance_id,
            "session_key": binding.session_key,
            "member_token": binding.member_token,
        }
        origin = self._enrollment_origin(session)
        if origin:
            try:
                profile = await self._offer(
                    binding.member_token, "/account/members", self.registration_token,
                    {**body, "binding_pinned": False, **origin},
                )
            except ClientError as error:
                if getattr(error, "http_status", None) != 405:
                    raise
                self.require_approved(session)
                profile = await self._offer(
                    binding.member_token, "/members", self.registration_token,
                    {**body, "binding_pinned": False},
                )
            # The account-only fields must never reach the session.
            public = {k: v for k, v in profile.items() if k not in {"origin", "cutoff_message_id"}}
            result = await self.confirm_member(session, public, owner_id)
            self._remember_message_owner(session)
            return result
        try:
            profile = await self._offer(
                binding.member_token,
                "/members",
                self.registration_token,
                {**body, "binding_pinned": self.is_static(session.identity)},
            )
        except ClientError as err:
            if err.code != "invalid_request":
                raise
            # Earlier Servers do not recognize the pin flag. They also
            # have no takeover route. Upon upgrade they default to pinned.
            profile = await self._offer(
                binding.member_token, "/members", self.registration_token, body
            )
        result = await self.confirm_member(session, profile, owner_id)
        self._remember_message_owner(session)
        return result

    async def _offer(self, token: str, path: str, account: str, body: dict) -> dict:
        """Ask the Server to accept a credential. From then on it may have done so."""
        new = token in self._never_sent
        self._never_sent.discard(token)
        try:
            return await self._upstream.request(
                "POST", path, account, body=body, member_auth=False
            )
        except ClientError as exc:
            if new and exc.code != "unavailable":  # An error is an answer: it did not.
                self._never_sent.add(token)
            if self.account_token and exc.code in {"unauthorized", "session_expired", "session_revoked"}:
                raise _joining.sign_in(self._profile_path, self._has_app) from None
            raise

    async def _member_of(self, token: str) -> str | None:
        """The member that a credential of this address works for, or None if it is refused."""
        try:
            profile = await self._upstream.request("GET", "/members/me", token)
        except ClientError as exc:
            if exc.code in {"not_registered", "unauthorized"}:
                return None
            raise
        if not is_uuid(profile.get("member_id")):
            raise unavailable()
        return profile["member_id"].lower()

    def _refused_lately(self, session: Session) -> bool:
        return (
            session.last_refusal is not None
            and monotonic() - session.last_refusal[0] < REFUSAL_REPEAT_SECONDS
        )

    def _recorded_members(self, session: Session, token: str) -> frozenset[str]:
        """The members that this Client recorded for a credential at this address."""
        found = self._confirmed_members(session, token)
        if session.pending_bind is not None and token == session.pending_bind[1]:
            found |= {session.pending_bind[0].lower()}
        return found

    def _confirmed_members(self, session: Session, token: str) -> frozenset[str]:
        """Those that the Server named for it. An unanswered connection names none."""
        found = {session.member_id} if token == session.binding.member_token else set()
        binding = replace(session.binding, member_token=token)
        for address in (self.state_profile, *self._server_aliases):
            found.add((self._notices.binding_member(binding_scope(address, binding)) or (None,))[0])
        return frozenset(member.lower() for member in found if member)

    async def _standing(self, session: Session, token: str) -> tuple[str, str, str]:
        """What the Server says about one credential: ``works``, ``retired``, ``released``,
        ``unused`` or ``refused``, with its member and role. Only ``refused`` can still work.

        ``retired`` and ``released`` need a receipt for exactly this credential that names its
        member (mcp-client-v1.md#session-attachment, #854). A bare 401 proves nothing.
        """
        if (member_id := await self._member_of(token)) is not None:
            return "works", member_id, ""
        recorded = self._recorded_members(session, token)
        for path in ("/members/me/retirement", "/members/me/displacement"):
            try:
                receipt = await self._upstream.request("GET", path, token)
            except ClientError as exc:
                if exc.code not in {"not_registered", "unauthorized", "not_found"}:
                    raise
                continue
            if not is_uuid(receipt.get("member_id")):
                raise unavailable()
            member_id = receipt["member_id"].lower()
            if recorded and member_id not in recorded:
                continue
            if path.endswith("/retirement"):
                if receipt.get("retired") is True:
                    return "retired", member_id, str(receipt.get("role_description"))
            elif receipt.get("kind") in {"released", "displaced"}:
                return "released", member_id, ""
        return "refused" if self._may_be_held(token) else "unused", "", ""

    def _may_be_held(self, token: str) -> bool:
        return token not in self._never_sent

    async def may_drop(self, session: Session, token: str) -> bool:
        """Whether no Server can still accept a credential of this session."""
        if not self._may_be_held(token):
            return True
        return (await self._standing(session, token))[0] not in {"works", "refused"}

    async def _may_replace(self, session: Session) -> bool:
        """The same for the credential in use. A released or displaced one has ended."""
        if session.displaced_info is not None or session.unbound and not session.withheld:
            return True
        token = session.binding.member_token
        if self.is_static(session.identity) and token == self._stored_binding(session).member_token:
            # The owner's profile keeps this one, and only the owner can connect the binding.
            return await self._member_of(token) is None
        return await self.may_drop(session, token)

    def _keeps(self, session: Session, token: str) -> bool:
        """Whether it is the session's own and never had a member here, so that it can stay.

        A withheld session's own may be stored only with the connection that it was sent for.
        """
        return (
            token == session.binding.member_token
            and not self._confirmed_members(session, token)
            and not (session.withheld and session.pending_bind is not None)
        )

    async def _may_join(self, session: Session) -> bool:
        """Whether the credential in use can take a member: it never had one here (#854).

        Then a connection needs no second credential, and none has to give way for it.
        """
        token = session.binding.member_token
        return (
            not self.is_static(session.identity)
            # An older Client can have recorded the end of one that belongs to another address.
            and (session.withheld or not session.unbound and session.displaced_info is None)
            and not self._confirmed_members(session, token)
            and (
                not self._may_be_held(token)
                or (await self._standing(session, token))[0] == "refused"
            )
        )

    async def _judge(self, session, held, *, place_retired=False) -> Verdict:
        """The one place that decides what happens to a session's credentials (#854).

        The Server is asked about each credential by itself, the working one first. Only its
        answer about exactly that credential counts, not that the account has no such member.
        ``held`` is the account's own active member for the session. ``place_retired`` says that
        the Server refused the account's place for the session as retired.
        """
        tokens = []
        if session.withheld or not session.unbound and session.displaced_info is None:
            tokens.append(session.binding.member_token)
        if session.pending_bind is not None:
            tokens.append(session.pending_bind[1])
        theirs, unknown, refused, retired = set(), set(), {}, {}
        for token in dict.fromkeys(tokens):
            standing, member_id, role = await self._standing(session, token)
            if standing == "works":
                if held is None or member_id != held["member_id"].lower():
                    theirs.add(token)
            elif standing == "refused":
                if self._keeps(session, token):
                    unknown.add(token)
                else:
                    refused[token] = self._recorded_members(session, token)
            elif standing == "retired":
                retired[member_id] = role, binding_scope(
                    self.state_profile, replace(session.binding, member_token=token)
                )
        if theirs or unknown or refused or held is not None:
            return Verdict(frozenset(theirs), refused, None, frozenset(unknown))
        for member_id, (role, scope) in retired.items():
            if await self._owns_retired(member_id, place_retired):
                return Verdict(frozenset(), {}, (member_id, role, scope))
        if place_retired and self.account_token is not None:
            # Its credential is withheld or was replaced. Which recorded member was it?
            recorded = self._notices.session_members(
                self._stored_binding(session), self.is_static(session.identity)
            )
            mine = [m for m in recorded if await self._owns_retired(m, False)]
            if len(mine) == 1:
                role = self._notices.member_role(recorded[mine[0]], mine[0]) or "Retired member"
                return Verdict(frozenset(), {}, (mine[0], role, recorded[mine[0]]))
        return Verdict(frozenset(), {}, None)

    async def _owns_retired(self, member_id: str, place_retired: bool) -> bool:
        if self.account_token is None:
            return place_retired  # The enrollment key has no other way to ask.
        try:
            await self._upstream.request(
                "GET", f"/members/{member_id}/archive", self.account_token, member_auth=False
            )
        except ClientError as exc:
            if exc.code != "not_found":
                raise
            return False
        return True

    async def _archive(self, session, member_id, role, scope) -> None:
        owner_id = await self.verify_account() or session.owner_id
        self.require_approved(session)
        session.scope = self._notices.canonical_member_scope(self.state_profile, member_id, scope)
        session.member_id, session.owner_id = None, owner_id
        with suppress(sqlite3.Error):  # The watcher can retry the local archive.
            self.archive_session(
                session, {"member_id": member_id, "role_description": role, "retired": True}
            )

    async def register(
        self, session: Session, params: dict, *, passive: bool = False
    ) -> dict:
        check = self._sync_retirement
        if check is None:
            raise unavailable()
        async with self._binding_changes, session.verification:
            if passive and self._refused_lately(session):
                raise self.refused_error(session)
            try:
                profile = await self.read_member(session, check)
            except ClientError as exc:
                if exc.code not in {"not_registered", "unauthorized"} and (
                    exc.code != "binding_unbound" or passive
                ):
                    raise
                profile = await self._join(session, params, check)
            if (
                self._watching
                and not session.workers
                and self._start_session is not None
            ):
                self._start_session(session)
            # A register or enroll writes the DSH path again, as the contract says.
            self._refresh_session_dsh_state(session)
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

    def managed_session(self, identity):
        return self._workers is not None and self._workers.owns(identity)

    async def resolve(
        self, identity: tuple[str, str], install, session_ref: dict | None, *, folder: str | None = None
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
        if row is None or row["state"] == "pending":
            if session_ref.get("helper"):
                raise ClientError(
                    "invalid_request", "Helper sessions cannot join.\n"
                    "Next step: let the chat that started you make this TeamUp call.",
                )
            if not self.registration_token:
                raise _joining.sign_in(self._profile_path, self._has_app)
            if self.account_token and self._admission_reservation(identity[0]) is False:
                row = self._notices.admit_session(
                    identity, row["member_token"] if row else self._new_credential(),
                    session_ref["kind"], self.state_profile,
                    folder,
                )
        elif row["state"] == "approved" and folder is not None and not session_ref.get("helper"):
            self._notices.fill_admission_folder(identity, folder)
        if row is None:
            row = self._notices.add_session(
                *identity, self._new_credential(), "pending", session_ref["kind"],
                server_url=self.state_profile,
            )
            if row["state"] == "pending" and not self.managed_session(identity):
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
            raise _joining.approval(self._profile_path, identity, removed=True)
        if self.managed_session(identity) or session_ref["kind"] in PERSISTED_LEASE_KINDS:
            self.set_lease(identity, Lease(session_ref["kind"], session_ref["id"]))
        if row["state"] == "pending":
            if self._admission_reservation(identity[0]) is True:
                raise ClientError(
                    "session_pending", 'Worker installation.\nTell the person: "This app uses a TeamUp key '
                    'that is reserved for background workers. Please give it the key of an ordinary installation."',
                )
            raise _joining.approval(self._profile_path, identity, removed=False)
        return self.sessions.get(identity) or self._add_session(
            self._session_binding(row),
            self._notices.session_member_binding(self.state_profile, identity),
        )

    def _refresh_dsh_state(self, kind) -> None:
        """Re-read the DSH state configuration the connect writer owns.

        A path that cannot be saved never fails the call that asked for it:
        the last known path stays, and the next connect or register tries again.
        """
        if kind != "dsh" or self._dsh_connect is None:
            return
        try:
            read, value = self._dsh_connect()
        except (ConfigError, OSError) as error:
            logging.getLogger(__name__).warning(
                "The DSH wake state path could not be saved (%s); the last known path "
                "stays and the next connect or register tries again.",
                type(error).__name__,
            )
            return
        if read:
            self._dsh_state = value

    def _refresh_session_dsh_state(self, session: Session) -> None:
        """A connect or register with the same key: write the DSH path again,
        and drop what the DSH app last refused for this chat."""
        lease = self.leases.get(session.identity)
        self._refresh_dsh_state(
            lease.kind if lease is not None else getattr(session, "kind", None)
        )
        if lease is None:
            return
        forget = getattr(self._drivers.get(lease.kind), "forget_refusal", None)
        if forget is not None:
            forget(lease.address)

    def claim_worker_leases(self, install_id: str) -> None:
        """Replace loaded fallback leases and wake delivery for the whole installation."""
        # The native kind was identified when the fallback was installed.
        # Only its delivery route changes. Publish none if any deletion fails.
        replacements = {
            identity: Lease("managed-worker", identity[1])
            for identity, lease in self.leases.items()
            if identity[0] == install_id and self.managed_session(identity) and lease.kind != "managed-worker"
        }
        if replacements:
            self._notices.delete_session_leases(replacements)
            self.leases.update(replacements)
        # Even a session the supervisor did not claim can now resume delivery.
        for identity, session in self.sessions.items():
            if identity[0] == install_id:
                session.harness_changed.set()
                session.reachability_changed.set()

    def set_lease(self, identity: tuple[str, str], lease: Lease) -> Lease:
        self.identify(identity, lease.kind)
        if self.managed_session(identity):
            # The supervisor owns the native session. Never persist a fallback
            # lease to a desktop or a different host for this installation.
            lease = Lease("managed-worker", identity[1])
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
        if self.managed_session(session.identity):
            return True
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

    def worker_actor(self, identity, member):
        session = self.sessions.get(identity)
        if session is None or session.member_id != member:
            raise ClientError("not_found", "Worker binding unavailable")
        binding = self.binding_snapshot(session)
        return binding.server_profile, binding.account_id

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
        # Delivery must see neither a standalone driver nor a final refusal
        # while the worker journal is still deciding who owns this session.
        pending = self._workers is not None and self._workers.ownership_pending(identity)
        return WakeTarget(
            identity=identity,
            member_id=session.member_id,
            member_token=session.binding.member_token,
            scope=session.scope,
            revision=session.revision,
            binding_epoch=session.binding_epoch,
            wake_connected=not pending and session.wake_connected
            and not session.unbound
            and session.displaced_info is None,
            lease=None if pending else self.leases.get(identity),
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

    def _driver_usable(self, lease) -> tuple[bool, str | None]:
        """Whether the lease's driver can wake it now, and why not.

        A driver may publish ``unusable_reason(address)``, which reads its own
        state and never the network. A driver without it is always usable.
        """
        if lease is None:
            return False, None
        driver = self._drivers.get(lease.kind)
        if driver is None:
            return False, None
        reason = getattr(driver, "unusable_reason", None)
        if reason is None:
            return True, None
        why = reason(lease.address)
        return why is None, why

    def _base_reachability(self, session: Session, driver_attached: bool | None = None) -> dict:
        if (
            not session.wake_connected
            or session.unbound
            or session.displaced_info is not None
        ):
            return {"state": "disabled", "rooms": []}
        lease = self.leases.get(session.identity)
        if driver_attached is None:
            driver_attached, _ = self._driver_usable(lease)
        return reachability_report(
            permission=self._notices.wake(
                *session.identity,
                server_url=self.state_profile,
                member_id=session.member_id,
            ),
            default_enabled=self._notices.console_wake_enabled(),
            driver_attached=driver_attached,
            failing=self._failing(session),
            held=lease is not None and self._notices.dispatch_held(lease.dispatch_key),
        )

    def wake_readiness(self, session: Session) -> dict:
        """The heartbeat report plus the blocker an Agent can act on (mcp-client-v1.md#wake-readiness)."""
        lease = self.leases.get(session.identity)
        kind = lease.kind if lease is not None else getattr(session, "kind", None)
        attached, unusable = self._driver_usable(lease)
        readiness = wake_readiness(
            self._base_reachability(session, attached),
            wake_connected=session.wake_connected,
            polling=self.polling(session),
            permission=self._notices.wake(
                *session.identity,
                server_url=self.state_profile,
                member_id=session.member_id,
            ),
        )
        dsh_state = self._dsh_state
        if self._dsh_state_reader is not None:
            try:
                # The same profile the connect writer updates, read at report time.
                dsh_state = self._dsh_state_reader()
            except (ConfigError, OSError, ValueError):
                dsh_state = self._dsh_state
        override = dsh_driver_blocker(
            kind, self._drivers.get("dsh") is not None, dsh_state, unusable=unusable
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
            raise self.unbound_error(session)
        joining = session.withheld
        fresh_token = session.binding.member_token if joining else self._new_credential()
        updated_binding = Binding(
            binding_key=session.binding.binding_key,
            member_token=fresh_token,
            harness_instance_id=session.binding.harness_instance_id,
            session_key=session.binding.session_key,
            codex_install=session.binding.codex_install,
            harness=session.binding.harness,
        )
        session.refused_since = session.last_refusal = None
        session.binding = updated_binding
        session.scope = binding_scope(self.state_profile, updated_binding)
        session.member_id = None
        session.owner_id = None
        session.unbound = session.withheld = False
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
        if (
            self._watching and not joining and not session.workers
            and self._start_session is not None
        ):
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
                profile = await self.verify_member(session, sync_retirement, ask=False)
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
                if (
                    session.binding.member_token != token
                    and not await self._may_replace(session)
                ):
                    # Only the unanswered bind has ended. The session keeps the other one.
                    self._clear_intent(session, token)
                    return None
                session.binding = replace(session.binding, member_token=token)
                self._notices.bring_member(self.state_profile, target_id)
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
        if session.binding.member_token != token and not await self._may_replace(session):
            return None  # The session keeps its own, and the owner can release this one.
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
        self._notices.bring_member(self.state_profile, target_id)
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
            if association and not same_actor
            and (previous_token != token or session.member_id is None)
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
        session.refused_since = session.last_refusal = None
        session.identity_ready.clear()
        session.unbound = session.withheld = False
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
        discard_credential: bool = False,
    ) -> dict:
        async with self._binding_changes, session.verification:
            account = self._account_bearer(session, owner)
            if owner:
                return await self._release_place(
                    session, sync_retirement, account, owner_override, discard_credential
                )
            if owner_override:
                raise ClientError(
                    "unauthorized", "Only the Client owner may override a cooldown"
                )
            try:
                await self.read_member(session, sync_retirement)
            except ClientError as exc:
                if exc.code == "not_registered":
                    raise self.unbound_error(session) from None
                raise
            self.require_binding(session)
            member_id = session.member_id
            assert member_id is not None
            receipt = await self._request_release(
                session, sync_retirement, account, member_id, "/members/me/release",
                {"member_token": session.binding.member_token},
            )
            self._apply_local_unbound(session, member_id, receipt["binding_epoch"])
            return receipt

    async def _request_release(
        self, session, check, account, member_id, route, body, *, hold=True
    ) -> dict:
        try:
            if hold:
                await self._hold(session)
            receipt = await self._upstream.request(
                "POST", route, account, member_auth=False, body=body
            )
            if (
                receipt.get("member_id") != member_id
                or receipt.get("released") is not True
                or not is_integer(receipt.get("binding_epoch"), 1)
            ):
                raise unavailable()
        except (ClientError, OSError, asyncio.CancelledError) as exc:
            if hold:
                await self._restore_after_rejection(session, check, exc)
            raise
        return receipt

    async def _release_place(self, session, check, account, owner_override, discard) -> dict:
        """Free the session's place at the Server, whatever this Client has recorded.

        The one way back from every state (mcp-client-v1.md#session-attachment, #854): the
        Server says which member it holds for the session, and the next registration or
        connection starts with a new credential, or with one that never had a member. Nothing
        local changes before the Server has answered, and a repeat after an interruption finishes
        the local part. A credential that the account could not get back is deleted only if a
        person confirmed it.
        """
        listing = await self._account_members(account)
        held = self._held_in(session, listing)
        verdict = await self._judge(session, held)
        if verdict.retired is not None:
            await self._archive(session, *verdict.retired)
            raise self.retired_error()
        kept = verdict.theirs if held is not None else frozenset()
        mine = {str(member.get("member_id")).lower() for member in listing}
        lost = any(not members & mine for members in verdict.refused.values())
        if (verdict.theirs - kept or lost) and not discard:
            raise self.loss_error(bool(verdict.theirs - kept))
        # One that never had a member here stays, and joins again. So nothing is lost (#854).
        stays = session.binding.member_token in kept | verdict.unknown
        receipt: dict = {"member_id": None, "released": False}
        if held is not None:
            # The listed epoch keeps a delayed command from releasing a later binding.
            receipt = await self._request_release(
                session, check, account, held["member_id"],
                f"/account/members/{held['member_id']}/release",
                {"binding_epoch": held["binding_epoch"], "owner_override": owner_override},
                hold=not stays,
            )
        self.require_approved(session)
        if session.pending_bind is not None and session.pending_bind[1] not in kept:
            self._clear_intent(session, session.pending_bind[1])
        if stays:
            session.last_refusal = None  # The next call asks again.
            return receipt
        member_id = receipt["member_id"] or session.member_id
        session.withheld = False
        self._detach(session, member_id, receipt.get("binding_epoch", session.binding_epoch))
        if held is not None:
            self._emit(BindingTransition(
                "released", member_id, session.scope, session.binding_epoch, session.identity
            ))
        return receipt

    async def _held_by_account(self, session, account) -> dict | None:
        """The active member that the Server holds for this session in the account."""
        return self._held_in(session, await self._account_members(account))

    async def _account_members(self, account) -> list[dict]:
        listing = await self._upstream.request(
            "GET", "/account/members", account, member_auth=False
        )
        if not isinstance(listing.get("members"), list):
            raise unavailable()
        return listing["members"]

    @staticmethod
    def _held_in(session, members) -> dict | None:
        return next((
            member for member in members
            if (member.get("bound_harness"), member.get("bound_session_key")) == session.identity
        ), None)

    async def _request_bind(self, session, path, account, body) -> dict:
        """Bind; a conflict over a place that no active member holds means a retired one."""
        async def bind():
            return await self._offer(body["member_token"], path, account, body)

        try:
            return await bind()
        except ClientError as conflict:
            if conflict.code != "conflict":
                raise
            unheld = False
            with suppress(ClientError):
                unheld = await self._held_by_account(session, account) is None
            if not unheld:
                raise
        try:
            return await bind()  # The place may have been freed in between.
        except ClientError as exc:
            if exc.code != "conflict":
                raise
        verdict = await self._judge(session, None, place_retired=True)
        if verdict.theirs:
            raise self.other_account_error()
        if verdict.refused:
            raise self.refused_error(session)
        if verdict.retired is not None:
            await self._archive(session, *verdict.retired)
        error = self.retired_place_error(unknown=bool(verdict.unknown))
        if verdict.unknown:
            self._mark_refused(session, error)
        raise error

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
            if self._workers is not None and session.identity[0] == self._workers.install_id:
                raise ClientError("conflict", "Workers receive their members from the supervisor.")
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
                    if session.unbound:
                        raise self.unbound_error(session)
            if (
                session.pending_bind is not None
                and session.pending_bind[0] != target_id
            ):
                raise self.unsettled_error(session)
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
            own = session.member_id == target_id or (
                session.pending_bind is None and await self._may_join(session)
            )
            if (
                not own
                and (session.pending_bind or (None, None))[1] != session.binding.member_token
                and not await self._may_replace(session)
            ):
                if await self._member_of(session.binding.member_token) is not None:
                    raise ClientError(
                        "conflict",
                        "This session already works with another member at this Server. Call "
                        "teamup_register to use it, or release it before connecting to another.",
                    )
                raise self.refused_error(session)
            earlier = session.pending_bind is not None
            if not earlier:
                candidate = session.binding.member_token if own else self._new_credential()
                session.pending_bind = self._notices.start_bind(
                    self._record_profile(session.identity),
                    session.identity,
                    target_id,
                    candidate,
                )
            assert session.pending_bind is not None
            pending_id, token = session.pending_bind
            if pending_id != target_id:
                raise self.unsettled_error(session)
            if self.is_static(session.identity):
                # Preserve recovery of earlier transfers. A new credential has
                # not left this Client and can be discarded if preflight fails.
                try:
                    members = await self._origin_members()
                    self.require_approved(session)
                    if any(m.get("member_id") == target_id and m.get("origin") == "normal" for m in members):
                        raise ClientError("normal_member_pinned", "Use a session of its own for this member.")
                except (ClientError, OSError, asyncio.CancelledError):
                    if not earlier:
                        self._clear_intent(session, token)
                    raise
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
                result = await self._request_bind(session, path, account, body)
            except (ClientError, OSError, asyncio.CancelledError) as exc:
                if isinstance(exc, ClientError) and exc.code != "unavailable":
                    with suppress(ClientError, OSError):
                        # An earlier attempt whose answer was lost may have bound it.
                        if session.pending_bind and (
                            # Only this request used it for that member, and it stays stored.
                            not earlier and token == session.binding.member_token
                            or await self.may_drop(session, token)
                        ):
                            self._clear_intent(session, token)
                if held is not None:
                    await self._restore_after_rejection(held, sync_retirement, exc)
                if isinstance(exc, ClientError) and exc.code == "conflict":
                    if session.pending_bind is not None or self._may_be_held(
                        session.binding.member_token
                    ) and not session.unbound:
                        error = self.refused_error(session)
                        self._mark_refused(session, error)
                        raise error from None
                    raise self.held_error(session) from None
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
            # A reconnect writes the DSH path again, as the contract says.
            self._refresh_session_dsh_state(session)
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
            if harness == "managed-worker" and session.kind:
                harness = session.kind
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

    def decide_session(
        self, identity: tuple[str, str], state: str, *, owner_decision: bool = False
    ) -> dict:
        """Apply the owner's decision from local state alone, in the order received.

        It makes no Server request and waits for nothing, so any sequence of
        decisions ends in the state of the last one. A rejection records, with the
        decision, whether the Server is owed a release; the worker makes it
        (mcp-client-v1.md#session-attachment). ``owner_decision`` is the owner's own
        decision for exactly this session, which is what a proof records
        (member-origin.md#the-proof).
        """
        if identity[0] not in self._install_harnesses:
            raise ClientError("not_found", "Unknown session")
        session = self.sessions.get(identity)
        if (
            state == "rejected"
            and session is not None
            and self._on_invalidate_binding is not None
        ):
            self._on_invalidate_binding(session)
        if state == "rejected":
            # A session an older Client rejected may not have been looked at yet.
            self._notices.resolve_upgraded_releases(self._may_hold_binding)
            return {"state": state, "server_release": self._reject(identity)}
        history_available = self.worker_history_available(recheck=True)
        if owner_decision and not history_available:
            raise ClientError("unavailable", "Worker history cannot be read. No approval was recorded.")
        if owner_decision and self._worker_reserved(identity[0]):
            raise ClientError(
                "conflict",
                "This installation is or was set up for background workers, so the owner "
                "cannot approve one of its sessions as their own.",
            )
        if not self._notices.decide_session(
            *identity, state, server_url=self.state_profile, owner_decision=owner_decision
        ):
            raise ClientError("not_found", "Unknown session")
        # No wait separates this from the store's transaction above.
        self._decisions[identity] = self._decisions.get(identity, 0) + 1
        self._refused_since.pop(identity, None)
        if session is None:
            row = self._notices.session(*identity)
            self._add_session(
                self._session_binding(row),
                self._notices.session_member_binding(self.state_profile, identity),
            )
        return {"state": state}

    def _end_removed_approvals(self, sessions: list[Session]) -> None:
        """End the approval of sessions whose installation is no longer configured.

        No session can use such an approval any more: it ends as a rejection does,
        and the member binding it holds is owed to the Server. Like the owner's
        rejection, it leaves a session with a pending retirement alone. The owner
        is told once, by the start that ended the approvals
        (mcp-client-v1.md#session-attachment).
        """
        try:
            for session in sessions:
                if not self.suspended(session):
                    self._reject(session.identity)
        finally:
            # Also when a write fails: the next start no longer sees the sessions
            # whose rejection is already recorded.
            ended = Counter(
                session.identity[0]
                for session in sessions
                if session.identity in self._decisions
            )
            for installation, count in ended.items():
                logging.getLogger(__name__).warning(
                    "Installation %r is not in the Client configuration, so %d approved "
                    "session(s) lost approval. If you add it back, approve each session "
                    "again with teamup-client sessions.",
                    installation, count,
                )

    def _reject(self, identity: tuple[str, str]) -> str:
        """Record a rejection and whether it owes the Server a release.

        Local state only. Returns ``pending`` when a release is owed after it,
        ``none`` when nothing is.
        """
        row = self._notices.session(*identity)
        if row is not None and row["state"] == "rejected":
            # Rejecting a rejected session again is no new decision (joining.md): nothing
            # is written and no decision is counted, so a release that is under way goes
            # on. While one is still owed, the watch for a late enrollment starts again.
            if not self._owes_release(identity):
                return "none"
            self._refused_since.pop(identity, None)
            self._release_owed.set()
            return "pending"
        approved = row is not None and row["state"] == "approved"
        if not self._notices.decide_session(*identity, "rejected"):
            raise ClientError("not_found", "Unknown session")
        # No wait separates this from the store's transaction above.
        self._decisions[identity] = self._decisions.get(identity, 0) + 1
        self._refused_since.pop(identity, None)
        self.leases.pop(identity, None)
        self._notices.delete_session_lease(*identity)
        active = self.sessions.pop(identity, None)
        if active is not None and self._stop_session is not None:
            self._stop_session(active)
        if approved:
            # The store recorded the release as owed with the decision.
            owed = not self._holds_no_binding(identity)
            if not owed:
                self._notices.settle_session_release(
                    self._record_profile(identity), identity, None
                )
        else:
            # A release owed from before this decision stays owed: its records may
            # show the member unbound while a refused credential is still watched.
            owed = self._owes_release(identity)
        self._release_owed.set()
        return "pending" if owed else "none"

    def _owes_release(self, identity: tuple[str, str]) -> bool:
        return any(
            (row["harness_instance_id"], row["session_key"]) == identity
            for row in self._notices.sessions_owing_release()
        )

    def _holds_no_binding(self, identity: tuple[str, str]) -> bool:
        """Whether local records already show the Server holds nothing for the session."""
        profile = self._record_profile(identity)
        saved = self._notices.session_member_binding(profile, identity)
        return identity in self.retired or (
            saved is not None
            and saved["state"] != "bound"
            and self._notices.pending_bind(profile, identity) is None
        )

    def _may_hold_binding(self, row: dict) -> bool:
        """Whether a session an older Client rejected can hold a binding on the Server."""
        identity = (row["harness_instance_id"], row["session_key"])
        profile = self._record_profile(identity)
        saved = self._notices.session_member_binding(profile, identity)
        return not self._holds_no_binding(identity) and (
            saved is not None
            or self._notices.pending_bind(profile, identity) is not None
            or self._notices.binding_member(
                binding_scope(self.state_profile, self._session_binding(row))
            )
            is not None
        )

    async def release_rejected(self, identity: tuple[str, str]) -> str:
        """Release the member binding a rejected session's credential still holds.

        The Client owns the rejection and the Server owns the binding, so this
        uses the Server's owner release route and works only from durable state:
        it runs the same way after the decision, on a retry and after a restart
        (mcp-client-v1.md#session-attachment). Returns ``released``, ``none``
        when the Server holds nothing for the session, or ``pending``.

        Nothing waits for it and it holds no lock while it waits for the Server.
        The owner may decide again at any time, so after every wait it reads the
        session's state again and, unless the session is still rejected and owes
        its release by the same decision as when the attempt began, gives up
        without touching local state. What it read from the Server belongs to
        that decision only: the session may have bound again since.
        """
        # A bind that began before the rejection finishes first, so its candidate
        # credential is seen below. No bind can begin for a rejected session.
        async with self._binding_changes:
            pass
        decision = self._decisions.get(identity, 0)

        def stands() -> bool:
            return self._decisions.get(identity, 0) == decision and self._owes_release(identity)

        owed = next(
            (
                row
                for row in self._notices.sessions_owing_release()
                if (row["harness_instance_id"], row["session_key"]) == identity
            ),
            None,
        )
        if owed is None:
            return "none"  # Approved again, or already settled.
        profile = self._record_profile(identity)
        saved = self._notices.session_member_binding(profile, identity)
        intent = self._notices.pending_bind(profile, identity)
        token = (
            saved["member_token"]
            if saved is not None
            else self._own_credential(self._session_binding(owed))
        )
        if token is None:
            return "pending"  # Owed to the Server at another address, never to this one.
        if self.account_token is None:
            return "pending"  # Only a signed-in account may release a binding.
        released = None
        refused = []  # Credentials the Server refused: a request may still bind them.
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
                if exc.code == "not_registered" and stands():
                    refused.append(credential)
                    continue  # Confirmed below before it counts as "nothing bound".
                return "pending"
            if not stands() or not isinstance(member, dict):
                return "pending"  # Approved meanwhile: nothing is sent.
            self._refused_since.pop(identity, None)
            member_id, epoch = member.get("member_id"), member.get("binding_epoch")
            if not (isinstance(member_id, str) and is_uuid(member_id)) or not is_integer(epoch, 1):
                return "pending"
            try:
                receipt = await self._upstream.request(
                    "POST",
                    f"/account/members/{member_id}/release",
                    self.account_token,
                    member_auth=False,
                    body={"binding_epoch": epoch, "owner_override": False},
                )
            except ClientError as exc:
                if exc.code in {"binding_unbound", "member_retired"} and stands():
                    continue
                # A cooldown, a changed epoch, a refused account token, a member of
                # another account and an unknown outcome all leave the release owed.
                return "pending"
            new_epoch = receipt.get("binding_epoch") if isinstance(receipt, dict) else None
            if (
                not stands()
                or new_epoch is None
                or receipt.get("member_id") != member_id
                or receipt.get("released") is not True
                or not is_integer(new_epoch, 1)
            ):
                # After an approval the release is not recalled: the approved
                # session learns of it from the Server's release receipt.
                return "pending"
            released = (member_id.lower(), new_epoch, credential)
        if released is not None:
            member_id, new_epoch, credential = released
            scope = self._notices.canonical_member_scope(
                self.state_profile,
                member_id,
                # The saved scope belongs to the saved member. A credential kept
                # beside another member's release must not carry that scope over.
                saved["scope"]
                if saved is not None
                and saved.get("scope")
                and credential == token
                and saved["member_id"] in (None, member_id)
                else binding_scope(
                    self.state_profile,
                    replace(self._session_binding(owed), member_token=credential),
                ),
            )
            # The release is recorded at once. While another credential of the
            # session is refused, that credential stays on record and the release
            # stays owed, so the quiet period below covers it too.
            if self._notices.settle_session_release(
                profile,
                identity,
                token if token in refused else credential,
                (member_id, scope, new_epoch, credential),
                owed=bool(refused),
            ):
                self._emit(
                    BindingTransition("released", member_id, scope, new_epoch, identity)
                )
            if not refused:
                return "released"
        else:
            try:
                # A disabled account makes the Server refuse its members' credentials
                # too. Asked after those refusals, an accepted account token shows
                # they meant "no member is bound by this credential".
                await console_account_owner(self._upstream.request, self.account_token)
            except ClientError:
                return "pending"
            if not stands():
                return "pending"
        # An enrollment or bind this Client gave up on can still reach the Server
        # and bind a credential that is refused now, so one refusal settles nothing.
        since = self._refused_since.get(identity)
        if since is None:
            self._refused_since[identity] = monotonic()
            return "pending"
        if monotonic() - since < REJECTED_RELEASE_QUIET_SECONDS:
            return "pending"
        if (
            saved is not None
            and not self._notices.binding_confirmed(saved)
            and self._own_credential(self._session_binding(owed)) is None
        ):
            return "pending"  # Only the other address can settle what it holds.
        del self._refused_since[identity]
        self._notices.settle_session_release(profile, identity, token)
        return "none"

    async def release_rejected_sessions(self) -> None:
        """Retry every owed release until the Server has none left to make."""
        def failed(error: Exception) -> None:
            # The type only: an error text may quote a request.
            logging.getLogger(__name__).error(
                "Releasing rejected sessions failed (%s); retrying", type(error).__name__
            )

        delay = REJECTED_RELEASE_RETRY_SECONDS
        self._release_owed.set()  # A worker that starts always makes a first pass.
        while True:
            await self._release_owed.wait()
            self._release_owed.clear()
            owed = False
            try:
                # Sessions an older Client rejected never had their binding released.
                # Decided once; a later pass finds nothing left to decide.
                self._notices.resolve_upgraded_releases(self._may_hold_binding)
                for row in self._notices.sessions_owing_release():
                    identity = (row["harness_instance_id"], row["session_key"])
                    if self.is_static(identity):
                        # The records under this identity are a static binding's.
                        continue
                    try:
                        owed = await self.release_rejected(identity) == "pending" or owed
                    except (ClientError, OSError, sqlite3.Error):
                        owed = True
                    except Exception as error:  # noqa: BLE001 - one session's defect must not starve the others
                        failed(error)
                        owed = True
            except Exception as error:  # noqa: BLE001 - the worker outlives a defect in one pass
                failed(error)
                owed = True
            if not owed:
                delay = REJECTED_RELEASE_RETRY_SECONDS
                continue
            with suppress(TimeoutError):
                # A new rejection is attempted without waiting out the backoff.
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
            raise self.unbound_error(session)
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

    def _stored_binding(self, session: Session) -> Binding:
        """The session with its own credential, also when another one is in use."""
        if self.is_static(session.identity):
            return self._static_bindings[session.binding.binding_key]
        return self._session_binding(self._notices.session(*session.identity))

    def withheld_report(self, session: Session) -> dict:
        """Why a session is withheld, for the owner's list. It holds no credential."""
        addresses = self._notices.credential_servers(
            self._stored_binding(session), self.is_static(session.identity)
        ) - {
            self.state_profile, *self._server_aliases,
        }
        return {
            "reason": "other_server_address",
            "belongs_to": sorted(self._notices.server_label(a) or a for a in addresses),
        }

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

    def local_message_binding(self, key, session_ref) -> ConfirmedBinding:
        """No resolve, approval, attachment or network verification on a local read."""
        identity, install = self.identity(key, session_ref)
        if session_ref is None or (
            session_ref["id"] != identity[1] and not (
                session_ref["kind"] in {"codex", "antigravity", "dsh"}
                and session_ref["id"].lower() == identity[1].lower()
            )
        ):
            raise ClientError("not_found", "No matching local message.")
        session = self.sessions.get(identity)
        if install is not None:
            row = self._notices.session(*identity)
            if not row or row["state"] != "approved" or row["harness"] not in (None, session_ref["kind"]):
                raise ClientError("unauthorized", "This session is not approved")
        if session is None or identity in self.pending_retirements or identity in self.retired:
            raise ClientError("unauthorized", "This session is not approved")
        if self.managed_session(identity):
            raise ClientError("unauthorized", "Worker controls require the supervisor")
        if session.unbound or session.inconsistent or session.displaced_info or not session.member_id:
            raise ClientError("not_found", "No matching local message.")
        binding = self.binding_snapshot(session)
        if binding.incarnation is None:
            raise ClientError("unauthorized", "This session is not approved")
        return replace(binding, chat_kind=session_ref["kind"])

    def _remember_message_owner(self, session: Session) -> None:
        # Only enrollment with this profile credential or verified account
        # equality proves ownership. A member token by itself does not.
        if self.owner_key and session.member_id:
            self._notices.remember_message_owner(
                self.server_profile, self.owner_key, session.member_id, session.owner_id or session.scope
            )

    def message_owner_scopes(self):
        if self.owner_key is None:
            return set()
        return self._notices.message_owner_scopes(self.server_profile, self.owner_key)

    def _message_incarnation(self, session: Session) -> str | None:
        approval = session.message_approval
        if not approval:
            return None
        if not self.is_static(session.identity) and self._notices.message_approval(session.identity) != approval:
            return None
        return binding_scope(approval, session.binding)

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
            session.binding_epoch,
            self._message_incarnation(session),
        )

    def console_sessions(self) -> tuple[ConsoleSession, ...]:
        admitted = self._notices.admissions()
        listed = []
        for identity, session in sorted(self.sessions.items()):
            if self.suspended(session) or session.unbound or session.displaced_info is not None:
                continue
            # A chat that joined by itself has no member yet, so its identity isn't ready
            # in a signed-in Console. It is listed as joined, without a member (joining.md).
            if not (session.identity_ready.is_set() or identity in admitted and session.member_id is None):
                continue
            listed.append(ConsoleSession(
                self.console_id(identity),
                self.leases[identity].kind if identity in self.leases else identity[0],
                identity[1],
                session.binding.member_token,
                session.revision,
                session.member_id,
                # Read when the row is described: this list is built for every read.
                partial(self._workspace_admission, identity, session),
            ))
        return tuple(listed)

    def _workspace_admission(self, identity, session) -> dict:
        """What a Workspace row says about how the chat joined: the five fields and `new`."""
        report = self._notices.admission_report(identity, session)
        report["new"] = report["joined_by_itself"] and not self._notices.admission_seen(identity)
        return report

    def _history_warning(self, filename: str) -> None:
        if not self._history_warned:
            logging.getLogger(__name__).warning(
                "Cannot read worker history in %s. Member classification is unavailable.", filename
            )
            self._history_warned = True

    def worker_history_available(self, *, recheck=False) -> bool:
        try:
            self._notices.check_worker_history()
            if self._read_history is not None and (recheck or not self._history_imported):
                pairs = self._read_history()
                if pairs is None:
                    self._history_imported = False
                    self._history_warning(self._journal_basename + ".workers.sqlite3")
                    return False
                if not self._history_imported:
                    self._notices.remember_worker_history(pairs)
                    self._history_imported = True
        except sqlite3.Error:
            self._history_warning(self._journal_basename + ".notices.sqlite3 (worker_installations)")
            return False
        return True

    def may_mark_chat(self, binding: ConfirmedBinding) -> bool:
        session = self.console_session(binding.session_id)
        if not session or session.kind != "codex" or not session.unpinned:
            return False
        try:
            return (
                not self.is_static(session.identity)
                and self.worker_history_available(recheck=True)
                and not self._worker_reserved(session.identity[0])
            )
        except (ClientError, sqlite3.Error, OSError):
            return False

    def _admission_reservation(self, install: str) -> bool | None:
        """Unknown permits waiting for approval only. Proof checks stay strict."""
        if self._workers is not None and self._workers.install_id == install:
            return True
        try:
            return self._notices.worker_installation(install)
        except sqlite3.Error:
            self._history_warning(self._journal_basename + ".notices.sqlite3 (worker_installations)")
            return None

    def _worker_reserved(self, install: str) -> bool:
        reserved = self._admission_reservation(install)
        if reserved is None:
            raise unavailable()
        return reserved

    def _enrollment_origin(self, session: Session) -> dict:
        identity = session.identity
        if self.account_token is None or self.is_static(identity) or not self.worker_history_available(recheck=True):
            return {}
        try:
            if self._notices.worker_installation(identity[0]):
                requester = self._workers.registration_requester(identity) if self._workers else None
                return {"origin": "worker", "requester_member_id": requester} if requester else {}
            if self._notices.session_proof(*identity):
                return {"origin": "normal"}
        except sqlite3.Error:
            # Unavailable evidence never grants a classification.
            pass
        return {}

    def knows_key(self, key: str) -> bool:
        """Whether a key belongs to the owner, an installation, a grant or a static binding."""
        if self.owner_key is not None and secrets.compare_digest(
            key.encode(), self.owner_key.encode()
        ):
            return True
        return key in self._installs or key in self._static or key in self._ticket_grants

    # How a member came in (member-origin.md) --------------------------------

    async def _bound_now(self, session: Session) -> dict | None:
        """The member the Server holds for this session right now, or None."""
        if self._sync_retirement is None:
            raise unavailable()
        try:
            return await self.verify_member(session, self._sync_retirement)
        except ClientError as exc:
            if exc.code in {
                "not_registered", "unauthorized", "binding_unbound", "binding_displaced",
                "member_identity_changed", "session_pending",
            }:
                return None
            raise

    def _origin_refusal(self, identity: tuple[str, str], member: dict | None) -> str | None:
        """Why this session may not be recorded at all, before the Server is asked."""
        if self._worker_reserved(identity[0]):
            return "conflict"
        if self.is_static(identity) or (member is not None and member.get("binding_pinned") is True):
            return "binding_pinned"
        if member is None:
            return "conflict"
        return None

    async def record_session_origin(
        self,
        identity: tuple[str, str],
        origin: str,
        expected_member_id: str,
        *,
        requester_member_id: str | None = None,
    ) -> dict:
        """The owner's one-time call for the member that the question showed.

        Refused before the Server is asked, with nothing written: an unknown session, an
        installation that is or was for workers, a static or pinned binding. The member is
        compared with the binding right before the call, and the call names exactly the ID
        that was supplied, never one looked up again.
        """
        if (origin == "worker") != (requester_member_id is not None):
            raise ClientError(
                "invalid_request",
                "A background worker names its requester; a normal session does not.",
            )
        session = self.sessions.get(identity)
        if session is None:
            raise ClientError("not_found", "Unknown session")
        if not self.worker_history_available(recheck=True):
            raise ClientError("unavailable", "Worker history cannot be read. Nothing was recorded.")
        if self._worker_reserved(identity[0]):
            raise ClientError(
                "conflict",
                "This installation is or was set up for background workers, so none of its "
                "sessions can be recorded as a normal session.",
            )
        if self.is_static(identity):
            raise ClientError(
                "binding_pinned",
                "This is a static binding, which several chats can share. Use a session of its own.",
            )
        if self.account_token is None:
            raise ClientError("unauthorized", "Sign in to record how a member came in")
        async with self._binding_changes:
            member = await self._bound_now(session)
            self.require_approved(session)
            if self._worker_reserved(identity[0]):
                raise ClientError("conflict", "This installation is reserved for workers.")
            if (
                member is None
                or not isinstance(member.get("member_id"), str)
                or member["member_id"].lower() != expected_member_id.lower()
            ):
                raise ClientError(
                    "conflict",
                    "The session holds another member now, or none at all. Nothing was recorded.",
                )
            if member.get("binding_pinned") is True:
                raise ClientError(
                    "binding_pinned",
                    "This member's binding is pinned, which several chats can share. "
                    "Use a session of its own.",
                )
            body = {"origin": origin}
            if requester_member_id is not None:
                body["requester_member_id"] = requester_member_id
            return await self._upstream.request(
                "POST",
                f"/account/members/{expected_member_id}/origin",
                self.account_token,
                body=body,
                member_auth=False,
            )

    async def _origin_members(self) -> list[dict]:
        listing = await self._upstream.request(
            "GET", "/account/members", self.account_token,
            query={"include_origin": "true"}, member_auth=False,
        )
        if not isinstance(listing.get("members"), list):
            raise unavailable()
        return [member for member in listing["members"] if isinstance(member, dict)]

    async def session_origins(self) -> dict:
        """Every session this Client knows, with the member it holds and what the Server recorded.

        The kinds come from the account's own member list on the Server, read every time, so
        nothing here can be outdated. ``readable`` is false when that list cannot be read.
        """
        if not self.worker_history_available(recheck=True):
            raise ClientError("unavailable", "Worker history cannot be read. Nothing was recorded.")
        members: list[dict] = []
        readable = False
        if self.account_token is not None:
            try:
                members = await self._origin_members()
                readable = True
            except ClientError:
                pass
        by_binding: dict[tuple[str, str], dict] = {}
        for member in members:
            if not isinstance(member, dict):
                continue
            harness, session_key = member.get("bound_harness"), member.get("bound_session_key")
            if isinstance(harness, str) and isinstance(session_key, str):
                by_binding[(harness, session_key)] = member
        rows = []
        for identity, session in sorted(self.sessions.items()):
            listed = by_binding.get(identity)
            member_id = session.member_id
            if isinstance(listed, dict) and isinstance(listed.get("member_id"), str):
                member_id = listed["member_id"]
            row = {
                "harness_instance_id": identity[0],
                "session_key": identity[1],
                "static": self.is_static(identity),
                "member_id": member_id,
                "name": listed.get("name") if isinstance(listed, dict) else None,
                "origin": listed.get("origin") if isinstance(listed, dict) else None,
                "binding_pinned": bool(listed.get("binding_pinned")) if isinstance(listed, dict) else False,
                "readable": readable,
            }
            row["refusal"] = self._origin_refusal(
                identity, listed
            )
            row["eligible"] = row["refusal"] is None and readable and row["origin"] == "unknown"
            rows.append(row)
        return {"readable": readable, "sessions": rows}
