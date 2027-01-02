"""Optional, process-bound loopback web listener for the TeamUp Client."""

import asyncio
import concurrent.futures
import hmac
import json
import re
import secrets
import selectors
import socket
import socketserver
import sqlite3
import sys
import threading
from contextlib import AsyncExitStack, ExitStack, asynccontextmanager, suppress
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from itertools import count
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from typing import TYPE_CHECKING
from urllib.parse import parse_qs, urlencode, urlsplit

if TYPE_CHECKING:
    from socketserver import BaseServer as ThreadingUnixStreamServer
else:
    ThreadingUnixStreamServer = getattr(socketserver, "ThreadingUnixStreamServer", None)

from ._config import ConfigError, ProfileDestinationChanged
from ._console_cache import OFFLINE_VIEWS, ChatScope
from ._console_data import (
    MAX_BEFORE,
    ROOM_PAGE_LIMIT,
    ConsoleReader,
    expected_actor,
    installed_client_version,
)
from ._console_previews import (
    PREVIEW_PAGE,
    ROOM_READ_DENIALS,
    PreviewScope,
    RoomPreviews,
)
from ._failure import CONNECTION_FAILED, FAILURES, direct, exchange_step
from ._ipc_operations import OPERATIONS, TASK_FINISH_FIELDS, valid_params
from ._local import LocalError
from ._protocol import REQUEST_LIMIT, decode_json, is_integer, is_string, is_uuid
from .ipc import ClientError

NATIVE_GENERATION_PROBE_SECONDS = 3
NATIVE_GENERATION_TOTAL_SECONDS = 6
REJECT_DRAIN_SECONDS = 1
# A stopping listener waits at most this long for requests that are still running.
LISTENER_STOP_SECONDS = 0.15
CONSOLE_REQUEST_SECONDS = 18
ROOM_REQUEST_SECONDS = 60 if sys.platform == "win32" else CONSOLE_REQUEST_SECONDS
ROOM_READ_PATHS = {
    "/api/room", "/api/room-members", "/api/room-board", "/api/tasks",
    "/api/task-events", "/api/room-archive",
}
CONSOLE_LOGIN_SECONDS = 15
ACCOUNT_CHECK_SECONDS = 4
# How long a recorded failure class is reported: the Client outlives the window (#572).
FAILURE_SECONDS = 300
# Loopback reads share one account session check, asked no more often than this.
ACCOUNT_READ_SECONDS = 5
# After a slower answer a write asks once more. This only makes it less likely to miss
# a revocation made during the check. It doesn't limit how old the last answer can be.
ACCOUNT_ANSWER_SECONDS = 1
WORKSPACE_INVENTORY_SECONDS = 30
NO_GRANT_MAX_VIEW_AGE_SECONDS = 15 * 60
ROOM_SCOPE_READS = OFFLINE_VIEWS | {"/api/room-members", "/api/room-board"}
WORKSPACE_RESPONSE_RESERVE_SECONDS = 0.5
STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/console.css": ("console.css", "text/css; charset=utf-8"),
    "/console-settings.mjs": ("console-settings.mjs", "text/javascript; charset=utf-8"),
    "/console.js": ("console.js", "text/javascript; charset=utf-8"),
    "/console-maintenance-notice.mjs": ("console-maintenance-notice.mjs", "text/javascript; charset=utf-8"),
    "/console-destination.mjs": ("console-destination.mjs", "text/javascript; charset=utf-8"),
    "/console-updates.mjs": ("console-updates.mjs", "text/javascript; charset=utf-8"),
    "/console-history.mjs": ("console-history.mjs", "text/javascript; charset=utf-8"),
    "/console-sessions.mjs": ("console-sessions.mjs", "text/javascript; charset=utf-8"),
    "/console-hidden-rooms.mjs": ("console-hidden-rooms.mjs", "text/javascript; charset=utf-8"),
    "/console-room-share.mjs": ("console-room-share.mjs", "text/javascript; charset=utf-8"),
    "/console-dms.mjs": ("console-dms.mjs", "text/javascript; charset=utf-8"),
    "/console-members.js": ("console-members.js", "text/javascript; charset=utf-8"),
    "/console-board.js": ("console-board.js", "text/javascript; charset=utf-8"),
    "/console-tasks.js": ("console-tasks.js", "text/javascript; charset=utf-8"),
    "/console-sessions.js": ("console-sessions.js", "text/javascript; charset=utf-8"),
    "/console-focused-rooms.mjs": ("console-focused-rooms.mjs", "text/javascript; charset=utf-8"),
    "/jet-pair.png": ("jet-pair.png", "image/png"),
}
FOCUSED_ROOM_READS = {
    "/api/child-rooms": "children",
    "/api/room-invitations": "invitations",
    "/api/room-leadership": "leadership/candidates",
    "/api/room-trusted-pool": "trusted-pool",
    "/api/room-visible-to": "visible-to",
}
FOCUSED_ROOM_WRITES = {
    "/api/child-rooms": "children",
    "/api/room-invitations": "invite_to_room",
    "/api/room-lease": "lease/extend",
    "/api/room-leadership": "handoff_room_leadership",
    "/api/room-deputy": "leadership/deputy",
    "/api/room-trusted-pool/proposals": "trusted-pool/proposals",
}
CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; "
    "connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'"
)


class ConsoleSession:
    def __init__(
        self, reader, sign_in, remember_scope, offline_cache=None, *,
        verify_saved_account=None, managed_connection=None, finish_update=None,
        sign_outs=None, clock=None, no_grant_max_view_age=NO_GRANT_MAX_VIEW_AGE_SECONDS,
        account_checked=False, destination=None, current_destination=None, personal_failure=None,
    ):
        self.reader = reader
        self.remember_scope = remember_scope
        self._sign_in = sign_in
        self.account_based = sign_in is not None
        # A Console with a saved account token is session-checked even without
        # a sign-in callback (#675): being checked is separate from being able
        # to sign in.
        self.account_checked = account_checked or self.account_based
        self._lock = asyncio.Lock()
        self._login_task = None
        self.cache = offline_cache
        self._clock = clock
        self._no_grant_max_view_age = no_grant_max_view_age
        self._connection = None
        self.connection = "live" if reader is not None else "connecting"
        self._account = None
        self._account_verified_at = None
        self._scopes = None
        self._view_revision = 0
        self._authority_epoch = 0
        self._scope_revision = 0
        self._history_epoch = secrets.token_hex(16)
        self._native_generation = None
        self._native_generation_seen = False
        self._native_generation_cursor = 0
        self._native_workspace_lock = asyncio.Lock()
        self._needs_reauthentication = False
        self._sign_outs = sign_outs
        self._sign_out_reason = (
            offline_cache.sign_out_reason(remember_scope) if offline_cache
            else sign_outs.reason() if sign_outs else None
        )
        self._sync = None
        self._inventory = None
        self._last_workspace = None
        self._verify_saved_account = verify_saved_account
        self._saved_account_check = None
        self._read_check = None
        self._read_checked_at = None
        self._open_read_checks = set()
        self._writes = set()
        self.managed_connection = managed_connection
        self._preview_bindings = {}
        self._preview_workspace_revision = None
        self._preview_subscriptions = []
        self._previews = RoomPreviews(
            self._preview_chat, self._preview_members, self._preview_presence,
            self._preview_generation, self._preview_authorized,
            denied=self._preview_denied,
        ) if self.cache is not None else None
        self.finish_update = finish_update
        # The display-safe destination, from ClientConfig.destination (#573).
        # `destination` belongs to the Workspace this Console holds: a value, or a
        # function when the profile's owner replaces it at a successful sign-in.
        # `current_destination` reads the profile as it is now, which is what the
        # next sign-in will use.
        self._destination = destination
        self._current_destination = current_destination
        # Why the personal Server cannot be used now, or None (#574).
        self._personal_failure = personal_failure
        # A Workspace saved for offline use is shown again after a restart, before
        # any reader exists. Listener threads read this flag, never the cache.
        self._offline_workspace = bool(
            offline_cache is not None and not self._sign_out_reason and offline_cache.holds(remember_scope)
        )
        # This Console's last failed Server exchange as (class, time, destination it
        # was about, number of the exchange), or None (#572). Listener threads read it,
        # so it is replaced whole.
        self._failure = None
        # Exchanges are numbered as they start: two can start within one tick of a coarse
        # clock. Per destination, the number of the newest one that the Server answered.
        self._exchanges = count()
        self._answered = {}
        self._ended_sign_ins = 0

    def _note_exchange(self, about, began, error=None, *, timed_out=False):
        """Record how an exchange with the Server at ``about`` ended, for a direct profile only.

        An edited profile gives the sign-in form and the Workspace different
        Servers. What one of them answers says nothing about the other. Exchanges
        with one Server can overlap: the one that started last counts, whichever
        ends last. Returns whether the exchange failed with a class and the Server has
        not answered a newer one, so that its caller may report the class.
        """
        last = self._failure
        same = last is None or last[2] == about
        newest = last[3] if last is not None and same else -1
        server = tuple(sorted((about or {}).items()))
        failure = CONNECTION_FAILED if timed_out else getattr(error, "failure", None)
        if failure in FAILURES and direct(about):
            if began > max(newest, self._answered.get(server, -1)) and (same or last[2] != self.destination):
                self._failure = failure, self._now(), about, began
            return began > self._answered.get(server, -1)
        elif not timed_out and (
            error is None or error.code != "unavailable" or getattr(error, "answered", False)
        ):
            # An answer from the Server, a TeamUp refusal included.
            self._answered[server] = max(began, self._answered.get(server, -1))
            if len(self._answered) > 8:  # One entry per edited destination; the oldest no longer matters.
                del self._answered[min(self._answered, key=self._answered.__getitem__)]
            if same and began > newest:
                self._failure = None
        return False

    def destination_status(self):
        """The destination shown now, with a failure class only when it was about that one."""
        shown, last = self.destination, self._failure
        result = {"destination": shown}
        if self._personal_failure is not None and (code := self._personal_failure()) is not None:
            result["failure"] = code
        if last is not None and last[2] == shown and self._now() - last[1] < FAILURE_SECONDS:
            result["failure"] = last[0]
        return result

    async def prepare_update(self):
        if self.managed_connection is not None:
            await self.managed_connection.shutdown()
        await self.close()
        return {"state": "stopping"}

    @property
    def connection(self):
        return getattr(self, "_connection", None)

    @connection.setter
    def connection(self, phase):
        previous = getattr(self, "_connection", None)
        self._connection = phase
        if phase != previous:
            # A connection-phase change is a reconnect: negotiated per-session
            # capabilities must be confirmed again before they are advertised.
            note = getattr(self.reader, "note_connection_change", None)
            if note is not None:
                note()

    async def connection_status(self):
        return self.managed_connection.status()

    def _now(self):
        return monotonic() if self._clock is None else self._clock()

    def status(self):
        ready = self.reader is not None and not self._needs_reauthentication
        return {"state": "ready" if ready else "sign_in_required"}

    def _signed_out(self):
        result = {"state": "sign_in_required"}
        if self._sign_out_reason:
            result["reason"] = self._sign_out_reason
        return result

    @property
    def destination(self):
        """Where this Console points: its Workspace's Server, else the next sign-in's.

        While the Console holds or shows a Workspace (a live one, one kept for
        re-authentication, or a saved one opened offline), that Workspace's
        destination is reported, whatever the profile file says, and sign-in is
        refused when the profile names another one. With no Workspace, the
        profile is read again on every call, so the sign-in form names the
        Server the next password goes to.
        """
        if not self._holds_workspace() and self._current_destination is not None:
            return self._current_destination()
        return self._workspace_destination()

    def _holds_workspace(self):
        return self.reader is not None or self._offline_workspace

    def _workspace_destination(self):
        value = self._destination
        return value() if callable(value) else value

    def checks_listener(self, *, private):
        """Whether requests on one of this Console's listeners wait for the session check.

        The TCP listener of every checked Console does. The private Unix socket
        does only for a Console attached to a headless Client (#675): it has no
        sign-in of its own and no offline cache, so nothing else on that socket
        asks the Server. A Console with its own sign-in keeps its socket's rules.
        """
        if not private:
            return self.account_checked
        return self.account_checked and not self.account_based and self.cache is None

    def loopback_signed_out(self):
        result = {"state": "sign_in_required"}
        if self._sign_out_reason == "session_revoked":
            result["reason"] = self._sign_out_reason
            if self.account_checked and not self.account_based:
                # Only a Console attached to a headless Client: the page shows
                # the two restore steps instead of a sign-in form (#675).
                result["restore"] = "client_login"
        return result

    def loopback_status(self):
        status = self.status()
        return status if status["state"] == "ready" else self.loopback_signed_out()

    def _reset_workspace_refresh(self):
        self._inventory = None
        self._account_verified_at = None
        if self._previews is not None:
            self._previews.reset()
            self._preview_bindings.clear()
            self._preview_workspace_revision = None
            self._unsubscribe_previews()
        self._scope_revision += 1
        task, self._sync = self._sync, None
        if task is not None and task is not asyncio.current_task():
            task.cancel()

    def _end_session(self, reason):
        self._reset_workspace_refresh()
        self._last_workspace = None
        # Listener threads read the reason once the reader is gone.
        self._sign_out_reason = reason
        self.reader = None
        self._offline_workspace = False
        self._failure = None
        self._ended_sign_ins += 1
        self.connection = "connecting"
        self._needs_reauthentication = False
        self._view_revision += 1
        self._authority_epoch += 1
        # The next account needs its own answer. Reads still waiting for this one keep it.
        self._read_check = None
        for task in self._writes:
            task.cancel()
        if self.cache is None:
            if self._sign_outs is not None and reason is None:
                self._sign_outs.clear()
            elif self._sign_outs is not None:
                self._sign_outs.record(reason)
        elif reason is not None:
            self.cache.record_sign_out(self.remember_scope, reason)
        else:
            self.cache.forget()

    def _end_if_offline_expired(self, grant):
        if (self.cache and not self._sign_out_reason and self.connection != "live"
                and self.cache.expired(grant, self.remember_scope)):
            self._end_session("offline_expired")

    async def login(
        self, username, password, *, private=False, remember_scope=None,
        remember_offline=False, grant=None,
    ):
        async with self._lock:
            if remember_scope is not None:
                self._end_if_offline_expired(grant)
                if self._sign_out_reason:
                    return self._signed_out()
            if self.reader is not None and (not self.cache or self.connection != "connecting"):
                return self.status()
            if self._sign_in is None:
                return {"state": "unavailable"}
            if not all(
                is_string(value, limit, require_content=False)
                for value, limit in ((username, 64), (password, 128))
            ):
                return {"state": "wrong_credentials"}
            self._login_task = asyncio.current_task()
            # The Server this attempt goes to, as the panel names it (#572).
            about, began = self.destination, next(self._exchanges)
            try:
                async with asyncio.timeout(CONSOLE_LOGIN_SECONDS) as limit:
                    if remember_scope is not None and self.reader is None and self._verify_saved_account:
                        await asyncio.shield(self._probe_saved_account())
                        if self._sign_out_reason:
                            return self._signed_out()
                    # A sign-in for a Workspace this Console holds must go to that
                    # Workspace's Server. The profile's owner compares when it reads
                    # the profile, so nothing is sent to another one (#573).
                    pinned = (
                        {"workspace_destination": (self._workspace_destination(),)}
                        if self._current_destination is not None and self._holds_workspace() else {}
                    )
                    # After the account check above, which may have failed, and during
                    # which the profile may have been edited: the sign-in reads it now.
                    about, began = self.destination, next(self._exchanges)
                    exchange_step.set(None)
                    authenticated = await self._sign_in(username, password, remember_scope, **pinned)
                    if self.cache is None:
                        reader, authenticated_scope = authenticated
                    else:
                        reader, authenticated_scope, profile_credential, owner = authenticated
            except ClientError as error:
                reportable = self._note_exchange(about, began, error)
                if error.code == "session_revoked" and self.cache:
                    self._end_session("session_revoked")
                    return self._signed_out()
                if error.code in {"unauthorized", "invalid_request"}:
                    return {"state": "wrong_credentials"}
                if error.code == "rate_limited":
                    return {"state": "rate_limited"}
                # Without the class when the profile was edited during the attempt, since
                # it belongs to a Server that is no longer the one shown, or when a
                # newer exchange with that Server was already answered.
                if reportable and self.destination == about:
                    return {"state": "unavailable", "failure": error.failure}
                return {"state": "unavailable"}
            except TimeoutError:
                # The limit of the whole sign-in, or a local error of the same type. Only
                # a wait for the Server is a connection failure: during later local work
                # the Server has answered, and before the first request it was not asked.
                step = exchange_step.get() if limit.expired() else None
                if step == "waiting":
                    step = CONNECTION_FAILED
                if step in FAILURES:
                    ended = ClientError("unavailable", "The sign-in reached its time limit")
                    ended.failure = step
                    if self._note_exchange(about, began, ended) and self.destination == about:
                        return {"state": "unavailable", "failure": step}
                elif step == "answered":
                    self._note_exchange(about, began)
                return {"state": "unavailable"}
            except ProfileDestinationChanged:
                # Nothing was sent and nothing is forgotten: the Workspace stays, and
                # the same sign-in works once the profile names its Server again.
                return {"state": "profile_unavailable"}
            except ConfigError:
                if self.cache and grant is not None and self.cache.forget(grant):
                    self._offline_workspace = False
                return {"state": "profile_unavailable"}
            except (LocalError, OSError, sqlite3.Error):
                return {"state": "unavailable"}
            finally:
                self._login_task = None
            if remember_scope is not None:
                self._end_if_offline_expired(grant)
                if self._sign_out_reason:
                    return self._signed_out()
            previous_account = self._account
            self._reset_workspace_refresh()
            self.reader = reader
            self._needs_reauthentication = False
            self._sign_out_reason = None
            self._note_exchange(about, began)
            result = self.status()
            if self.cache:
                if owner != previous_account:
                    self._last_workspace = None
                self._account = owner
                self._account_verified_at = self._now()
                self.connection = "updating"
                self._view_revision += 1
                self._authority_epoch += 1
                if private and remember_offline and owner and authenticated_scope == self.remember_scope:
                    result["offline_grant"] = self.cache.issue(
                        authenticated_scope, owner, grant, profile_credential=profile_credential,
                    )
                else:
                    self.cache.forget()
                self.cache.clear_sign_out()
            elif self._sign_outs is not None:
                self._sign_outs.clear()
            if private:
                result["authenticated_scope"] = authenticated_scope
            return result

    def _workspace_authority(self, admission):
        if self._sign_out_reason is not None:
            return "denied"
        if self._needs_reauthentication:
            return "reauth_required"
        if admission is not None:
            if self.reader is not None and self._account is not None and self._account != admission[0]:
                return "denied"
            return "authorized"
        if self.reader is None:
            return "denied"
        if (
            self._account_verified_at is None
            or self._now() - self._account_verified_at >= self._no_grant_max_view_age
        ):
            return "reauth_required"
        return "authorized"

    def _workspace_response(self, result, admission, *, authority=None):
        resolved_authority = self._workspace_authority(admission) if authority is None else authority
        snapshot = {
            **(result or {"rooms": [], "sessions": []}),
            "connection": self.connection,
            "authority": resolved_authority,
            "workspace_poll_supported": True,
            "room_previews_supported": True,
            "expected_actor_supported": True,
            "room_history_epoch": self._history_epoch,
        }
        if admission is not None:
            snapshot.update(last_synced_at=self.cache.last_synced_at(), offline_expires_at=admission[1])
        if self._needs_reauthentication:
            snapshot["reauthenticate"] = True
        return snapshot

    def _fallback_workspace(self, grant, admission, authority):
        if (
            authority == "authorized"
            and self.reader is not None
            and self._last_workspace is not None
            and self._last_workspace[0] == self._account
            and self._last_workspace[1] == self._history_epoch
        ):
            return self.reader.workspace_with_wake_status(self._last_workspace[3])
        if admission is not None:
            return self.cache.view(grant, self.remember_scope, "/api/workspace", "")
        return None

    def _cached_view(self, path, query, grant):
        admission = self.cache.admission(grant, self.remember_scope)
        if admission and self.reader is not None and not self._preview_subscriptions:
            # Activation can observe a lost binding before the first inventory
            # installs the callbacks that normally discard its saved pages.
            denied = getattr(self.reader, "workspace_has_denied_binding", None)
            if denied is not None:
                saved = self.cache.view(grant, self.remember_scope, "/api/workspace", "")
                if saved and denied(saved):
                    self.cache.cutover()
                    self._last_workspace = None
                    self._history_epoch = secrets.token_hex(16)
                    self._authority_epoch += 1
        # An expired offline grant ends the session before any pane or
        # Workspace answer, so pane reads report the sign-out reason too.
        self._end_if_offline_expired(grant)
        if self._sign_out_reason:
            return self._signed_out()
        if path != "/api/workspace":
            if admission is None:
                # Without an offline grant there are no saved pages. While the
                # account is still authorized the pane read is only delayed.
                if self.reader is not None and self._workspace_authority(None) == "authorized":
                    return {"state": "unavailable"}
                return {"state": "sign_in_required"}
            result = self.cache.view(grant, self.remember_scope, path, query)
            return {**result, "cached": True} if result is not None else {"state": "unavailable"}
        if admission is None and self.reader is None:
            return {"state": "sign_in_required"}
        authority = self._workspace_authority(admission)
        result = self._fallback_workspace(grant, admission, authority)
        return self._workspace_response(result, admission, authority=authority)

    def _probe_saved_account(self):
        if self._saved_account_check is None or self._saved_account_check.done():
            self._saved_account_check = asyncio.create_task(self._check_saved_account())
        return self._saved_account_check

    async def _check_saved_account(self):
        # The saved account belongs to the profile this Client loaded, not to an
        # edited one that the sign-in form already names.
        about, began = self._workspace_destination(), next(self._exchanges)
        ended = self._ended_sign_ins

        def current():
            # Once a sign-in ended, a check started for it says nothing on the form.
            return self.reader is None and self._ended_sign_ins == ended

        try:
            async with asyncio.timeout(ACCOUNT_CHECK_SECONDS):
                await self._verify_saved_account()
        except ClientError as error:
            if current():
                self._note_exchange(about, began, error)
                if self._sign_out_reason is None and error.code == "session_revoked":
                    self._end_session("session_revoked")
        except OSError as error:
            if current() and isinstance(error, TimeoutError):
                self._note_exchange(about, began, timed_out=True)
        else:
            if current():
                self._note_exchange(about, began)

    async def _check_account(self, reader):
        about, began = self._workspace_destination(), next(self._exchanges)
        try:
            async with asyncio.timeout(ACCOUNT_CHECK_SECONDS):
                owner = await reader.verify_console_account(include_session_status=True)
            if owner is None and self._account is not None:
                raise ClientError("unavailable", "The Server did not confirm the account")
        except (ClientError, OSError) as error:
            if reader is self.reader:
                if isinstance(error, (ClientError, TimeoutError)):
                    self._note_exchange(
                        about, began, error if isinstance(error, ClientError) else None,
                        timed_out=isinstance(error, TimeoutError),
                    )
                if isinstance(error, ClientError) and error.code == "session_revoked":
                    self._end_session("session_revoked")
                else:
                    self.connection = "connecting"
                    self._view_revision += 1
                    self._previews.suspend()
                    if isinstance(error, ClientError) and error.code in {"session_expired", "unauthorized", "forbidden"}:
                        self._needs_reauthentication = True
                        self._authority_epoch += 1
                        self._previews.reset()
            return False
        if reader is not self.reader:
            return False
        self._note_exchange(about, began)
        if owner != self._account:
            self._end_session(None)
            return False
        if self._needs_reauthentication:
            self._authority_epoch += 1
        self._needs_reauthentication = False
        self._account_verified_at = self._now()
        return True

    def _retry_workspace_update(self, reader):
        if reader is self.reader and self._sync is asyncio.current_task() and self.connection == "updating":
            self.connection = "connecting"
            self._view_revision += 1

    async def _refresh_desktop_workspace(self, reader, *, poll):
        if not await self._check_account(reader):
            return None
        workspace_revision = reader.workspace_revision()
        if poll and self.connection == "live" and self._inventory is not None:
            snapshot, deadline, observed_revision = self._inventory
            if workspace_revision == observed_revision and self._now() < deadline:
                return snapshot, self._view_revision, workspace_revision, True
        revision = self._view_revision
        try:
            snapshot = await reader.workspace(
                directory_deadline=asyncio.get_running_loop().time() + 10,
                require_confirmed_bindings=True,
            )
        except (ClientError, OSError):
            snapshot = None
        if (reader is not self.reader or revision != self._view_revision
                or workspace_revision != reader.workspace_revision()):
            self._retry_workspace_update(reader)
            return None
        if snapshot is None or any(item["state"] == "unavailable" for item in snapshot["sessions"]):
            self.connection = "connecting"
            self._previews.suspend()
            self._view_revision += 1
            return None
        members = {
            item["id"]: item.get("member_id") for item in snapshot["sessions"] if item["state"] == "ready"
        }
        scopes = {
            (room["id"], join["session"]): ChatScope(
                room["id"], join["session"], members.get(join["session"]), join.get("membership_id"),
                join.get("current"), join.get("acknowledged"), room.get("history_policy"),
            )
            for room in snapshot["rooms"] for join in room["memberships"]
        }
        if self._scopes:
            scopes = {key: item.with_observed_policy(self._scopes.get(key)) for key, item in scopes.items()}
        recovering = self.connection != "live"
        scopes_changed = self._scopes != scopes
        reset = recovering or scopes_changed
        retained = {}
        if reset:
            retained = self.cache.saved_chat_scopes(scopes, owner=self._account, scope=self.remember_scope)
        if retained:
            # Publish confirmed room losses before generation verification can suspend a binding.
            candidate, _ = next(iter(retained.values()))
            retained = self.cache.commit_workspace(
                reader.for_offline_use(None, snapshot), reset=True, owner=self._account, scope=self.remember_scope,
                retain=retained, renew=False, recovering=recovering,
            )
            if retained is None:
                self._end_session("offline_expired")
                return None
            self._last_workspace = (self._account, self._history_epoch, workspace_revision, snapshot)
            self.connection = "updating"
            self._previews.suspend()
            self._view_revision += 1
            self._scope_revision += 1
            if scopes_changed:
                self._authority_epoch += 1
            revision = self._view_revision
            try:
                async with asyncio.timeout(ACCOUNT_CHECK_SECONDS):
                    generation = await reader.room_preview_generation(candidate.session, candidate.room)
            except (ClientError, OSError) as error:
                if (reader is self.reader and revision == self._view_revision
                        and isinstance(error, ClientError) and error.code in ROOM_READ_DENIALS):
                    # A definitive member check can itself advance the workspace revision.
                    self._invalidate_preview_scopes(session=candidate.session)
                self._retry_workspace_update(reader)
                return None
            if (reader is not self.reader or revision != self._view_revision
                    or workspace_revision != reader.workspace_revision()):
                self._retry_workspace_update(reader)
                return None
            if any(row[1] != generation for row in retained.values()):
                self._history_epoch = secrets.token_hex(16)
                self._last_workspace = None
                self._authority_epoch += 1
            retained = {key: row for key, row in retained.items() if row[1] == generation}
            for confirmed, _ in retained.values():
                scopes[(confirmed.room, confirmed.session)] = confirmed
        if reset:
            self._view_revision += 1
            self._scope_revision += 1
            if scopes_changed:
                self._authority_epoch += 1
        self._scopes = scopes
        committed = self.cache.commit_workspace(
            reader.for_offline_use(None, snapshot), reset=reset, owner=self._account, scope=self.remember_scope, retain=retained,
            recovering=recovering,
        )
        if committed is None:
            self._end_session("offline_expired")
            return None
        self.connection = "live"
        self._inventory = snapshot, self._now() + WORKSPACE_INVENTORY_SECONDS, workspace_revision
        self._last_workspace = (self._account, self._history_epoch, workspace_revision, snapshot)
        self._reconcile_previews(reader, snapshot, workspace_revision)
        return snapshot, self._view_revision, workspace_revision, False

    async def desktop_workspace(self, grant, *, poll=False):
        self._end_if_offline_expired(grant)
        if self._sign_out_reason:
            return self._signed_out()
        reader = self.reader
        if reader is None:
            snapshot = self._cached_view("/api/workspace", "", grant)
            if self._verify_saved_account and "offline_expires_at" in snapshot:
                self._probe_saved_account()
            return snapshot
        while reader is self.reader:
            if self._sync is None and self.connection == "connecting":
                if not await self._check_account(reader):
                    break
                if self.connection == "connecting":
                    self.connection = "updating"
            if self._sync is None:
                if self.connection == "updating":
                    snapshot = self._cached_view("/api/workspace", "", grant)
                    self._sync = asyncio.create_task(self._refresh_desktop_workspace(reader, poll=False))
                    return snapshot
                self._sync = asyncio.create_task(self._refresh_desktop_workspace(reader, poll=poll))
            task = self._sync
            try:
                result = await asyncio.shield(task)
            except asyncio.CancelledError:
                if not task.cancelled() or self._sync is task:
                    raise
                result = None
            finally:
                if task.done() and self._sync is task:
                    self._sync = None
            if reader is not self.reader or self.connection != "live":
                break
            if result is None:
                continue
            snapshot, revision, workspace_revision, reused = result
            if (revision == self._view_revision and workspace_revision == reader.workspace_revision()
                    and (poll or not reused)):
                return self._workspace_response(
                    reader.workspace_with_wake_status(snapshot),
                    self.cache.admission(grant, self.remember_scope),
                )
        return self._cached_view("/api/workspace", "", grant)

    def _reconcile_previews(self, reader, workspace, revision):
        self._preview_workspace_revision = revision
        if self._account is None:
            return
        members = {
            item["id"]: item["member_id"] for item in workspace["sessions"]
            if item["state"] == "ready" and is_uuid(item.get("member_id"))
        }
        bindings = {}
        for room in workspace["rooms"]:
            for join in room["memberships"]:
                session = join["session"]
                member = members.get(session)
                membership = join.get("membership_id")
                current, acknowledged = join.get("current"), join.get("acknowledged")
                if (
                    member is None or not isinstance(membership, str) or not re.fullmatch(r"[0-9a-f]{32}", membership)
                    or not is_integer(current, 1) or not is_integer(acknowledged, 0, current)
                ):
                    continue
                scope = PreviewScope(room["id"], session, member, membership, current, acknowledged)
                if (binding := reader.room_preview_binding(session)) is not None:
                    previous = self._preview_bindings.get(scope.key)
                    if previous is not None and previous[1] != binding:
                        old_scope, old_binding = previous
                        if (old_scope == scope and old_binding.token == binding.token
                                and reader.room_preview_binding_interrupted(old_binding)):
                            self._previews.reload(scope)
                        else:
                            self._previews.invalidate(scope.room, session)
                    bindings[scope.key] = scope, binding
        self._preview_bindings = bindings
        if bindings and not self._preview_subscriptions:
            self._preview_subscriptions = [
                reader.watch_room_preview_hints(self._preview_hint),
                reader.watch_room_preview_invalidations(self._preview_sync_reset),
            ]
        self._previews.reconcile(scope for scope, _ in bindings.values())

    def _preview_account_valid(self):
        return (
            self.reader is not None and self.connection == "live" and self._account is not None
            and self._account_verified_at is not None
            and self._now() - self._account_verified_at < WORKSPACE_INVENTORY_SECONDS
        )

    def _preview_authorized(self, scope):
        reader = self.reader
        if (
            not self._preview_account_valid()
            or reader.workspace_revision() != self._preview_workspace_revision
        ):
            return False
        current = self._preview_bindings.get(scope.key)
        return current is not None and current == (scope, reader.room_preview_binding(scope.session))

    async def desktop_tasks(
        self,
        reader,
        room,
        status,
        after,
        *,
        order="asc",
        before=None,
        limit=None,
    ):
        prior_readers = None
        room_readers = None
        if reader is self.reader and self._scopes is not None:
            prior_readers = frozenset(
                scope.session for scope in self._scopes.values()
                if scope.room == room and scope.member_id and scope.current is not None
                and scope.current == scope.acknowledged
            )
            joined = frozenset(
                scope.session for scope in self._scopes.values()
                if scope.room == room and scope.member_id
            )
            # No registered scope for the room yet is not a denial: pass None so the
            # reader falls back to the Workspace's authorized room memberships.
            room_readers = (prior_readers or joined) or None
        return await reader.tasks(
            room,
            status,
            after,
            order=order,
            before=before,
            limit=limit,
            prior_readers=prior_readers,
            room_readers=room_readers,
        )

    def room_history_scope(self, reader, session, room):
        current = self._preview_bindings.get((room, session))
        if (
            current is None or reader is not self.reader
            or self._inventory is None or self._now() >= self._inventory[1]
            or not self._preview_authorized(current[0])
        ):
            return None
        scope = current[0]
        if scope.current != scope.acknowledged:
            return None
        return reader.room_history_scope(
            session, room, scope.membership_id, scope.current, member_id=scope.member_id,
        )

    def _saved_chat_scope(self, reader, query, page):
        params = parse_qs(query)
        key = params.get("room", [None])[0], params.get("session", [None])[0]
        scope = self._scopes.get(key) if self._scopes else None
        board = page.get("board", {})
        if (scope is None or not is_uuid(scope.member_id) or not is_string(scope.membership_id)
                or not is_integer(scope.current, 1)
                or scope.current != scope.acknowledged
                or (scope.membership_id, scope.current, scope.acknowledged) != (
                    board.get("membership_id"), board.get("current"), board.get("acknowledged"),
                )):
            return None
        stamp = reader.room_history_scope(
            scope.session, scope.room, scope.membership_id, scope.current, member_id=scope.member_id,
        )
        return (scope, stamp.scope.server_generation) if stamp is not None else None

    async def _preview_chat(self, scope):
        reader = self.reader
        revision = self._scope_revision
        result = await reader.room(scope.session, scope.room, limit=PREVIEW_PAGE)
        board = result.get("board", {})
        if reader is self.reader and revision == self._scope_revision:
            self._observe_preview_board(scope.room, board.get("current"))
        if result.get("state") != "ready":
            return result
        if (
            board.get("current") != scope.current or board.get("acknowledged") != scope.acknowledged
            or board.get("membership_id") != scope.membership_id
        ):
            return {"state": "membership_changed"}
        stamp = reader.room_history_scope(
            scope.session, scope.room, scope.membership_id, scope.current, member_id=scope.member_id,
        )
        if stamp is not None:
            result = {**result, "_generation": stamp.scope.server_generation}
        return result

    async def _preview_members(self, scope):
        reader = self.reader
        revision = self._scope_revision
        result = await reader.room_members(scope.session, scope.room, include_presence=False)
        if result.get("state") != "ready":
            return result
        if reader is self.reader and revision == self._scope_revision:
            self._observe_preview_board(scope.room, result["current"])
        if result["current"] != scope.current or not any(
            member["id"] == scope.member_id and member.get("membership_id") == scope.membership_id
            and member["acknowledged"] == scope.acknowledged
            for member in result["members"]
        ):
            return {"state": "membership_changed"}
        return result

    async def _preview_presence(self, scope):
        return await self.reader.room_preview_presence(scope.session)

    async def _preview_generation(self, scope):
        return await self.reader.room_preview_generation(scope.session, scope.room)

    def _observe_preview_board(self, room, version):
        if room is not None and is_integer(version, 1) and any(
            key[0] == room and version > scope.current
            for key, (scope, _) in self._preview_bindings.items()
        ):
            self._invalidate_preview_scopes(room=room)

    def _invalidate_preview_scopes(self, *, room=None, session=None, invalidate_history=True):
        self._previews.invalidate(room, session)
        keys = [
            key for key in self._preview_bindings
            if (room is None or key[0] == room) and (session is None or key[1] == session)
        ]
        for key in keys:
            del self._preview_bindings[key]
            if invalidate_history:
                self.reader.invalidate_room_preview(key[1], key[0])
        if session is not None and room is not None and not keys and invalidate_history:
            invalidate = getattr(self.reader, "invalidate_room_preview", None)
            if invalidate is not None:
                invalidate(session, room)
        self._inventory = None
        # Fail closed: a fallback snapshot must not list a room or session this
        # session just invalidated.
        self._last_workspace = None
        self._view_revision += 1
        self._scope_revision += 1
        self._authority_epoch += 1
        if room is not None:
            self.cache.discard("/api/room", "", room=room)
        elif session is not None:
            self.cache.cutover()

    def _preview_denied(self, scope):
        self._invalidate_preview_scopes(room=scope.room, session=scope.session)

    def _preview_sync_reset(self, session, room):
        if room is None and session is None:
            self._history_epoch = secrets.token_hex(16)
            self._last_workspace = None
            self._previews.invalidate_generation()
            self._preview_bindings.clear()
            self._inventory = None
            self._view_revision += 1
            self._scope_revision += 1
            self._authority_epoch += 1
            self.cache.cutover()
        else:
            self._previews.rotate_revision()
            self._invalidate_preview_scopes(room=room, session=session, invalidate_history=False)

    def _preview_hint(self, session, room, invalidated=False):
        if invalidated:
            self._invalidate_preview_scopes(room=room, session=session, invalidate_history=False)
            revision = self.reader.workspace_revision()
            if self._preview_workspace_revision == revision - 1:
                self._preview_workspace_revision = revision
        else:
            self._previews.hint(session, room=room)

    def _unsubscribe_previews(self):
        for unsubscribe in self._preview_subscriptions:
            unsubscribe()
        self._preview_subscriptions.clear()

    async def desktop_previews(self, grant, *, after=None, room=None, session=None):
        self._end_if_offline_expired(grant)
        if not self._preview_account_valid():
            return {"state": "unavailable"}
        self._previews.prioritize((room, session) if room is not None else None)
        return self._previews.snapshot(
            after, inventory_current=self.reader.workspace_revision() == self._preview_workspace_revision,
        )

    def _invalidate_native_generation(self):
        if self._native_generation_seen:
            self._history_epoch = secrets.token_hex(16)
            self._native_generation_seen = False
            self._native_generation = None

    async def native_workspace(self, reader, deadline):
        async with self._native_workspace_lock:
            selected = None
            generation = None
            sessions = reader.native_generation_sessions()
            if sessions:
                start = self._native_generation_cursor % len(sessions)
                probe_deadline = min(deadline, asyncio.get_running_loop().time() + NATIVE_GENERATION_TOTAL_SECONDS)
                for offset in range(len(sessions)):
                    remaining = probe_deadline - asyncio.get_running_loop().time()
                    if remaining <= 0:
                        break
                    index = (start + offset) % len(sessions)
                    session = sessions[index]
                    self._native_generation_cursor = (index + 1) % len(sessions)
                    try:
                        async with asyncio.timeout(min(NATIVE_GENERATION_PROBE_SECONDS, remaining)):
                            observed = await reader.native_server_generation(session)
                    except (ClientError, OSError, TimeoutError):
                        continue
                    if observed is not None:
                        selected, generation = session, observed
                        self._native_generation_cursor = index
                        break
            if selected is None or (self._native_generation_seen and generation != self._native_generation):
                self._invalidate_native_generation()
            snapshot = await reader.live_workspace(directory_deadline=deadline)
            joined = any(room.get("memberships") for room in snapshot.get("rooms", []))
            if selected is None:
                return {"state": "unavailable"} if joined else {**snapshot, "room_history_epoch": self._history_epoch}
            try:
                async with asyncio.timeout_at(deadline):
                    if await reader.native_server_generation(selected) != generation:
                        self._invalidate_native_generation()
                        return {"state": "unavailable"} if joined else {**snapshot, "room_history_epoch": self._history_epoch}
            except (ClientError, OSError, TimeoutError):
                self._invalidate_native_generation()
                return {"state": "unavailable"} if joined else {**snapshot, "room_history_epoch": self._history_epoch}
            if self._native_generation_seen and generation != self._native_generation:
                self._history_epoch = secrets.token_hex(16)
            self._native_generation = generation
            self._native_generation_seen = True
            return {**snapshot, "room_history_epoch": self._history_epoch}

    async def maintenance_notice(self, reader):
        if reader is None or reader is not self.reader:
            return self._signed_out()
        result = await reader.maintenance_notice()
        return result if reader is self.reader else self._signed_out()

    async def desktop_read(self, reader, path, query, grant, operation):
        if self.connection != "live" or reader is None or reader is not self.reader:
            if operation is not None:
                operation.close()
            return self._cached_view(path, query, grant)
        if operation is None:
            return {"state": "not_found"}
        authority_epoch = self._authority_epoch
        scope_revision = self._scope_revision
        snapshot = await operation
        if self.reader is not reader:
            return {"state": "sign_in_required"}
        state = snapshot.get("state")
        if (
            path in ROOM_SCOPE_READS and state in ROOM_READ_DENIALS
            and scope_revision == self._scope_revision
        ):
            params = parse_qs(query)
            room = params.get("room", [None])[0]
            if room is not None:
                self._invalidate_preview_scopes(room=room, session=params.get("session", [None])[0])
                return snapshot
        if self._authority_epoch != authority_epoch:
            return {"state": "unavailable"}
        if self.connection != "live":
            admission = self.cache.admission(grant, self.remember_scope)
            if self._workspace_authority(admission) != "authorized":
                return self._cached_view(path, query, grant)
            if state == "unavailable":
                cached = self.cache.view(grant, self.remember_scope, path, query) if admission else None
                return {**cached, "cached": True} if cached is not None else snapshot
            return snapshot
        if path == "/api/room-board" and state == "ready":
            room = parse_qs(query).get("room", [None])[0]
            self._observe_preview_board(room, snapshot.get("board", {}).get("version"))
        if path in OFFLINE_VIEWS:
            if state == "unavailable":
                params = parse_qs(query)
                if self._preview_account_valid():
                    if path == "/api/room" and ("before" in params or "after" in params):
                        return snapshot
                    cached = self.cache.view(grant, self.remember_scope, path, query)
                    return {**cached, "cached": True} if cached is not None else snapshot
                self.connection = "connecting"
                self._previews.suspend()
                self._view_revision += 1
                return self._cached_view(path, query, grant)
            if state == "ready":
                provenance = self._saved_chat_scope(reader, query, snapshot) if path == "/api/room" else None
                kept = reader.for_offline_use(parse_qs(query).get("room", [None])[0], snapshot)
                if kept is None:
                    self.cache.discard(path, query)
                else:
                    self.cache.save(path, query, kept, chat_scope=provenance)
            else:
                self.cache.discard(path, query)
        return snapshot

    async def desktop_write(self, reader, operation, *, path=None, query=""):
        try:
            if (
                self.connection == "live" and reader is self.reader
                and await self._check_account(reader) and self.connection == "live"
            ):
                task = asyncio.create_task(operation)
                self._writes.add(task)
                try:
                    result = await task
                    if reader is self.reader and result.get("state") in {"ready", "rejected"}:
                        if path in {
                            "/api/room-board", "/api/room-archive", "/api/room-members/remove",
                            "/api/sessions/leave", "/api/sessions/retire", "/api/sessions/remove",
                        }:
                            params = parse_qs(query)
                            room = params.get("room", [None])[0]
                            session = (
                                params.get("session", [None])[0]
                                if path.startswith("/api/sessions/") else None
                            )
                            self._invalidate_preview_scopes(room=room, session=session)
                        else:
                            self._inventory = None
                            self._view_revision += 1
                            self._scope_revision += 1
                    return result
                except asyncio.CancelledError:
                    if reader is not self.reader:
                        return {"state": "unavailable"}
                    raise
                finally:
                    self._writes.discard(task)
            return {"state": "offline"}
        finally:
            operation.close()

    async def _confirm_session(self, reader):
        """Ask the Server about the account session now, and end it once revoked.

        True means the Server answered without reporting a revocation. Expiry and
        an older Server's generic denial leave the sign-in as it is.
        """
        about, began = self._workspace_destination(), next(self._exchanges)
        try:
            async with asyncio.timeout(ACCOUNT_CHECK_SECONDS):
                await reader.verify_console_account(include_session_status=True)
        except ClientError as error:
            if reader is self.reader:
                self._note_exchange(about, began, error)
            if error.code == "session_revoked":
                if reader is self.reader:
                    self._end_session("session_revoked")
                return False
            return error.code in {"session_expired", "unauthorized"}
        except OSError as error:
            if reader is self.reader and isinstance(error, TimeoutError):
                self._note_exchange(about, began, timed_out=True)
            return False
        if reader is self.reader:
            self._note_exchange(about, began)
        return True

    def _shared_read_check(self, reader):
        if self._read_check is None or (
            self._read_check.done() and self._now() - self._read_checked_at >= ACCOUNT_READ_SECONDS
        ):
            self._read_checked_at = self._now()
            self._read_check = asyncio.create_task(self._confirm_session(reader))
            self._open_read_checks.add(self._read_check)
            self._read_check.add_done_callback(self._open_read_checks.discard)
        return self._read_check

    def _superseded(self):
        if self.reader is None:
            return self.loopback_signed_out()
        raise ClientError("unavailable", "The Console signed in again")

    async def _fenced(self, reader, task):
        """Drop an answer or a failure that outlived the sign-in it belongs to."""
        task.add_done_callback(lambda done: done.cancelled() or done.exception())
        await asyncio.wait({task})
        return task.result() if reader is self.reader else self._superseded()

    async def loopback_read(self, reader, operation):
        """Answer a browser or Windows read only while its sign-in still holds."""
        task = asyncio.ensure_future(operation)
        try:
            if reader is self.reader:
                await asyncio.shield(self._shared_read_check(reader))
            return await self._fenced(reader, task) if reader is self.reader else self._superseded()
        finally:
            task.cancel()

    async def loopback_write(self, reader, operation, *, without_server=False):
        """Apply a browser or Windows write after a check that started once it arrived."""
        try:
            started = self._now()
            confirmed = await self._confirm_session(reader)
            if confirmed and reader is self.reader and self._now() - started >= ACCOUNT_ANSWER_SECONDS:
                confirmed = await self._confirm_session(reader)
            if reader is not self.reader:
                return self._superseded()
            if not confirmed and not without_server:
                return {"state": "unavailable"}
            task = asyncio.create_task(operation)
            self._writes.add(task)
            try:
                return await self._fenced(reader, task)
            finally:
                task.cancel()
                self._writes.discard(task)
        finally:
            operation.close()

    async def change_password(self, reader, credentials):
        async with self._lock:
            if reader is None or reader is not self.reader or self._needs_reauthentication:
                return {"state": "sign_in_required"}
            result = await reader.change_password(credentials)
            if result["state"] == "ready" and reader is self.reader:
                self._end_session("session_revoked")
            return result

    async def forget_offline(self, grant):
        async with self._lock:
            if self.cache.forget(grant):
                self._offline_workspace = False
        return {"state": "ready"}

    async def close(self):
        self._sign_in = None
        if self._previews is not None:
            self._unsubscribe_previews()
            await self._previews.close()
        background = [task for task in (
            self._sync, self._saved_account_check, *self._open_read_checks, *self._writes,
        ) if task is not None]
        for task in background:
            task.cancel()
        await asyncio.gather(*background, return_exceptions=True)
        if self._login_task is not None:
            task = self._login_task
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


class Handler(BaseHTTPRequestHandler):
    def __init__(self, *args, loop, session, secret, loopback_host=None, **kwargs):
        self._loop = loop
        self._loopback_host = loopback_host
        self._session = session
        self._reader = session.reader
        self._secret = secret
        self._disables_wake = False
        self._refused_locally = False
        self._body_consumed = False
        self._body_bytes_read = 0
        self._rejected_body_incomplete = False
        super().__init__(*args, **kwargs)

    def handle_one_request(self):
        self._body_consumed = False
        self._body_bytes_read = 0
        self._rejected_body_incomplete = False
        super().handle_one_request()

    def log_message(self, *_args):
        pass

    def setup(self):
        self.request.settimeout(6)
        super().setup()

    def _respond(self, status, content_type, data):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        if self._rejected_body_incomplete:
            self.send_header("Connection", "close")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _read_body(self, length, *, partial=False):
        data = self.rfile.read1(length) if partial else self.rfile.read(length)
        self._body_bytes_read += len(data)
        try:
            declared = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            declared = -1
        self._body_consumed = not self.headers.get("Transfer-Encoding") and 0 <= declared <= self._body_bytes_read
        return data

    def _discard_body(self, length):
        original_timeout = self.connection.gettimeout()
        deadline = monotonic() + REJECT_DRAIN_SECONDS
        try:
            while length:
                remaining = deadline - monotonic()
                if remaining <= 0:
                    return False
                self.connection.settimeout(remaining)
                chunk = self._read_body(min(length, 8192), partial=True)
                if not chunk:
                    return False
                length -= len(chunk)
            return True
        except OSError:
            return False
        finally:
            self.connection.settimeout(original_timeout)

    def _json(self, status, document):
        # Drain complete bounded bodies before replying to avoid Windows resets.
        # For invalid framing or oversized bodies, reply first and half-close;
        # then discard only a bounded raw prefix without interpreting chunks.
        after_response = False
        if self.command == "POST" and not self._body_consumed:
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                length = -1
            if self.headers.get("Transfer-Encoding") or not 0 <= length <= REQUEST_LIMIT:
                self.close_connection = self._rejected_body_incomplete = True
                after_response = True
            else:
                remaining = max(0, length - self._body_bytes_read)
                if not self._discard_body(remaining):
                    self.close_connection = self._rejected_body_incomplete = True
            self._body_consumed = True
        self._respond(
            status, "application/json; charset=utf-8", json.dumps(document).encode()
        )
        if after_response:
            try:
                self.wfile.flush()
                self.connection.shutdown(socket.SHUT_WR)
            except OSError:
                pass
            self._discard_body(REQUEST_LIMIT)

    def _origin_allowed(self, *, write=False):
        host = self._loopback_host or f"127.0.0.1:{self.server.server_address[1]}"
        origin = self.headers.get("Origin")
        return self.headers.get("Host") == host and (
            origin == f"http://{host}" or (origin is None and not write)
        )

    def _authorized(self):
        return hmac.compare_digest(
            self.headers.get("Authorization", "").encode("utf-8"), self._secret
        )

    def _guarded(self):
        """Whether this request needs the account session check on its listener."""
        return self._session.checks_listener(private=self._loopback_host is not None)

    def _private(self, *, explicit=False):
        """Note a private write: a profile that disables them answers it without the Server."""
        self._refused_locally = self._reader.private_operations_disabled(explicit=explicit)

    def _signed_out(self):
        if self._guarded():
            return self._session.loopback_signed_out()
        return {"state": "sign_in_required"}

    def do_GET(self):
        if not self._origin_allowed():
            self._json(403, {"state": "forbidden"})
            return
        try:
            target = urlsplit(self.path)
        except ValueError:
            self._json(400, {"state": "invalid_request"})
            return
        if target.path in STATIC and not target.query:
            name, content_type = STATIC[target.path]
            self._respond(
                200,
                content_type,
                files("teamup_client").joinpath("console", name).read_bytes(),
            )
            return
        if not self._authorized():
            self._json(401, {"state": "unauthorized"})
            return
        if target.path == "/api/connection" and not target.query:
            if self._loopback_host is None or self._session.managed_connection is None:
                self._json(404, {"state": "not_found"})
            else:
                self._run(self._session.connection_status())
            return
        if target.path == "/api/login" and not target.query:
            status = self._session.loopback_status() if self._guarded() else self._session.status()
            if self._loopback_host is not None:
                status["remember_scope"] = self._session.remember_scope
                if self._session.cache is not None:
                    status["offline_supported"] = True
            self._json(200, status)
            return
        if target.path == "/api/maintenance-notice":
            try:
                if target.query:
                    raise ValueError
                self._action_body(required=False)
            except ValueError:
                self._json(400, {"state": "invalid_request"})
                return
            if self._guarded():
                # The notice comes from the Server: a checked Console reads it
                # under the shared check and signs out with the same body.
                if self._reader is None:
                    self._json(409, self._signed_out())
                    return
                self._run(self._session.loopback_read(
                    self._reader, self._session.maintenance_notice(self._reader),
                ), desktop=True)
                return
            self._run(self._session.maintenance_notice(self._reader), desktop=True)
            return
        if target.path == "/api/destination":
            # Local configuration only: no sign-in, no upstream call, no connection gate.
            # The path is exact: any query, even an empty one, is refused.
            if "?" in self.path:
                self._json(400, {"state": "invalid_request"})
                return
            self._json(200, self._session.destination_status())
            return
        if target.path == "/api/versions":
            if target.query:
                self._json(400, {"state": "invalid_request"})
                return
            if self._reader is None:
                self._json(200, {
                    "client_version": installed_client_version(),
                    "server_version": None,
                    "server_state": "unavailable",
                })
                return
            self._run(self._reader.versions())
            return
        if self._loopback_host is not None and self._session.cache is not None:
            try:
                params = self._params(target.query)
                grant = self.headers.get("X-TeamUp-Offline-Grant")
                if target.path == "/api/workspace":
                    if params and params != {"poll": "1"}:
                        raise ValueError
                    self._run(self._session.desktop_workspace(grant, poll=bool(params)), desktop=True)
                    return
                if target.path == "/api/room-previews":
                    if not params.keys() <= {"after", "room", "session"}:
                        raise ValueError
                    if params.keys() & {"room", "session"}:
                        self._focused_room_scope(params, optional={"after"})
                    if "after" in params and not is_string(params["after"], 128):
                        raise ValueError
                    self._run(self._session.desktop_previews(grant, **params), desktop=True)
                    return
                operation = self._operation(target.path, target.query) if self._reader is not None else None
            except (ValueError, KeyError):
                self._json(400, {"state": "invalid_request"})
                return
            self._run(self._session.desktop_read(
                self._reader, target.path, urlencode(sorted(params.items())), grant, operation,
            ), desktop=True)
            return
        if self._reader is None:
            self._json(409, self._signed_out())
            return
        try:
            operation = self._operation(target.path, target.query)
        except (ValueError, KeyError):
            self._json(400, {"state": "invalid_request"})
            return
        if operation is None:
            self._json(404, {"state": "not_found"})
            return
        if self._guarded():
            operation = self._session.loopback_read(self._reader, operation)
        self._run(operation, desktop=self._guarded())

    def do_POST(self):
        if not self._origin_allowed(write=True):
            self._json(403, {"state": "forbidden"})
            return
        if not self._authorized():
            self._json(401, {"state": "unauthorized"})
            return
        try:
            target = urlsplit(self.path)
            if target.path == "/api/connection/stop-for-update":
                if self._loopback_host is None or self._session.finish_update is None:
                    self._json(404, {"state": "not_found"})
                    return
                if target.query:
                    raise ValueError
                self._action_body(required=False)
                self._run(
                    self._session.prepare_update(), after_response=self._session.finish_update,
                )
                return
            if target.path == "/api/connection" and not target.query:
                connection = self._session.managed_connection
                if self._loopback_host is None or connection is None:
                    self._json(404, {"state": "not_found"})
                    return
                action = self._action_body(required=True)
                if set(action) != {"intent"} or action["intent"] not in ("connected", "disconnected"):
                    raise ValueError
                self._run(connection.set_intent(action["intent"]))
                return
            if target.path == "/api/login":
                if target.query:
                    raise ValueError
                credentials = self._action_body(required=True)
                private = self._loopback_host is not None
                fields = {"username", "password"}
                optional = {"remember_scope"} if private else set()
                if private and self._session.cache is not None:
                    optional.add("remember_offline")
                if not fields <= credentials.keys() <= fields | optional:
                    raise ValueError
                if "remember_scope" in credentials and not (
                    isinstance(credentials["remember_scope"], str)
                    and re.fullmatch(r"[0-9a-f]{64}", credentials["remember_scope"])
                ):
                    raise ValueError
                if "remember_offline" in credentials and type(credentials["remember_offline"]) is not bool:
                    raise ValueError
                operation = self._session.login(
                    **credentials, private=private,
                    grant=self.headers.get("X-TeamUp-Offline-Grant") if private else None,
                )
            elif target.path == "/api/password":
                if self._loopback_host is None or self._session.cache is None:
                    self._json(404, {"state": "not_found"})
                    return
                credentials = self._action_body(required=True)
                if (target.query or set(credentials) != {"current_password", "new_password"}
                        or not all(is_string(value, 128, require_content=False) for value in credentials.values())):
                    raise ValueError
                operation = self._session.change_password(self._reader, credentials)
            elif target.path == "/api/offline-forget" and self._loopback_host is not None and self._session.cache is not None and not target.query:
                grant = self.headers.get("X-TeamUp-Offline-Grant")
                operation = self._session.forget_offline(grant)
            elif self._reader is None:
                self._json(409, self._signed_out())
                return
            else:
                operation = self._write_operation(target.path, target.query)
                refused = self._guarded() and self._refused_locally
                if operation is not None and self._session.cache is not None and not refused:
                    # A write the profile refuses itself changes nothing and asks
                    # the Server nothing, so the offline cache has no say in it.
                    operation = self._session.desktop_write(
                        self._reader, operation, path=target.path, query=target.query,
                    )
                if operation is not None and self._guarded():
                    operation = self._session.loopback_write(
                        self._reader, operation,
                        without_server=self._disables_wake or self._refused_locally,
                    )
        except (KeyError, TypeError, ValueError, RecursionError, OSError):
            self._json(400, {"state": "invalid_request"})
            return
        if operation is None:
            self._json(404, {"state": "not_found"})
            return
        self._run(operation, write=True)

    @staticmethod
    def _board_params(params):
        if (set(params) != {"session", "room"} or not is_uuid(params["room"])
                or not is_string(params["session"])):
            raise ValueError

    def _board_draft(self):
        draft = self._action_body(required=True)
        if (
            set(draft) != {"version", "rules", "protocol"}
            or not is_integer(draft["version"], 1)
            or not is_string(draft["rules"], 8000)
            or not is_string(draft["protocol"], 8000)
        ):
            raise ValueError
        return draft

    def _write_operation(self, path, query):
        if path == "/api/admin/session" and self._loopback_host is not None:
            if query:
                raise ValueError
            self._action_body(required=False)
            return self._reader.admin_session()

        if path == "/api/codex-owner-release":
            body = self._action_body(required=True)
            if query or set(body) != {"enabled"} or type(body["enabled"]) is not bool:
                raise ValueError
            return self._reader.codex_owner_release(body["enabled"])

        if path in {"/api/sessions/release-review", "/api/sessions/release-chat"}:
            params = self._params(query)
            if (set(params) != {"session", "expected_member"}
                    or not self._hex_id(params["session"], 64) or not is_uuid(params["expected_member"])):
                raise ValueError
            body = self._action_body(required=True)
            if path.endswith("/release-review"):
                if body:
                    raise ValueError
                return self._reader.codex_release(params["session"], params["expected_member"])
            if (set(body) != {"token", "no_turn_running", "responsibility"}
                    or not self._hex_id(body["token"], 64)
                    or body["no_turn_running"] is not True or type(body["responsibility"]) is not bool):
                raise ValueError
            return self._reader.codex_release(params["session"], params["expected_member"], body)

        if path == "/api/wake-settings":
            body = self._action_body(required=True)
            if query or set(body) != {"enabled"} or type(body["enabled"]) is not bool:
                raise ValueError
            self._disables_wake = not body["enabled"]
            return self._reader.wake_settings(body["enabled"])

        if path in {"/api/sessions/leave", "/api/sessions/retire", "/api/sessions/remove"}:
            params = self._params(query)
            required = {"session", "room"} if path.endswith("/leave") else {"session"}
            optional = {"membership_id"} if path.endswith("/leave") else set()
            if not (
                required <= params.keys() <= required | optional
                and self._hex_id(params["session"], 64)
            ):
                raise ValueError
            room_id = params.get("room")
            if room_id is not None and not is_uuid(room_id):
                raise ValueError
            membership_id = params.get("membership_id")
            if membership_id is not None and not self._hex_id(membership_id, 32):
                raise ValueError
            self._action_body(required=False)
            if path.endswith("/remove"):
                return self._reader.session_remove(params["session"])
            return self._reader.session_action(params["session"], room_id, membership_id)

        if path == "/api/sessions/seen":
            if query:
                raise ValueError
            body = self._action_body(required=True)
            if (
                set(body) != {"sessions"}
                or not isinstance(body["sessions"], list)
                or not all(isinstance(item, str) for item in body["sessions"])
            ):
                raise ValueError
            return self._reader.sessions_seen(body["sessions"])

        if path == "/api/room-archive":
            params = self._params(query)
            if set(params) != {"session", "room"} or not is_uuid(params["room"]):
                raise ValueError
            self._action_body(required=False)
            return self._reader.archive_room(params["session"], params["room"])

        if path == "/api/room-members/remove":
            params = self._params(query)
            if (
                set(params) != {"room", "session", "member"}
                or not self._hex_id(params["session"], 64)
                or not is_uuid(params["room"])
                or not is_uuid(params["member"])
            ):
                raise ValueError
            body = self._action_body(required=True)
            if set(body) != {"membership_id"} or not self._hex_id(body["membership_id"], 32):
                raise ValueError
            return self._reader.remove_room_member(
                params["session"], params["room"], params["member"], body["membership_id"],
            )

        if path == "/api/room-board":
            params = self._params(query)
            self._board_params(params)
            return self._reader.room_board(params["session"], params["room"], self._board_draft())

        if path in {
            "/api/room-share-tokens", "/api/room-share-tokens/revoke", "/api/room-share-tokens/redeem",
        }:
            params = self._params(query)
            self._share_scope(params)
            body = self._action_body(required=True)
            if path.endswith("/revoke"):
                if set(body) != {"share_id"} or not is_uuid(body["share_id"]):
                    raise ValueError
            elif path.endswith("/redeem"):
                if (
                    set(body) != {"share_token"}
                    or not is_string(body["share_token"], 128)
                    or not re.fullmatch(
                        r"tu1\." + re.escape(params["room"]) + r"\.[a-zA-Z0-9_-]{43}",
                        body["share_token"],
                    )
                ):
                    raise ValueError
            elif (
                not {"client_request_id"} <= body.keys() <= {"client_request_id", "username"}
                or not is_uuid(body["client_request_id"])
                or ("username" in body and not is_string(body["username"], 64))
            ):
                raise ValueError
            self._private(explicit=True)
            return self._reader.room_shares(
                params["session"], params["expected_member"], params["room"], body,
            )

        if path in FOCUSED_ROOM_WRITES:
            params = self._params(query)
            self._focused_room_scope(params)
            body = self._action_body(required=True)
            self._validate_focused_room_write(path, body)
            if path == "/api/room-invitations" or body.get("visibility") == "private":
                self._private()
            return self._reader.focused_room_write(
                params["session"], params["room"], FOCUSED_ROOM_WRITES[path], body
            )

        if path == "/api/hidden-rooms":
            params = self._params(query)
            if set(params) != {"session"} or not self._hex_id(params["session"], 64):
                raise ValueError
            body = self._action_body(required=True)
            # `visible_to` is required, so this can never create a room that is not hidden.
            if not {"name", "visible_to"} <= body.keys() <= {
                "name", "visible_to", "rules", "protocol", "history_policy",
            } or not valid_params(OPERATIONS["create_room"], body) or body["visible_to"] is None:
                raise ValueError
            self._private()
            return self._reader.create_hidden_room(params["session"], body)

        if path in ("/api/room-visible-to/grant", "/api/room-visible-to/revoke"):
            params = self._params(query)
            if set(params) != {"room"} or not is_uuid(params["room"]):
                raise ValueError
            body = self._action_body(required=True)
            if set(body) != {"username"} or not is_string(body["username"], 64):
                raise ValueError
            self._private()
            change = (
                self._reader.grant_room_visibility if path.endswith("/grant")
                else self._reader.revoke_room_visibility
            )
            return change(params["room"], body["username"])

        if path in ("/api/room-visible-to/enable", "/api/room-visible-to/disable"):
            params = self._params(query)
            if set(params) != {"room"} or not is_uuid(params["room"]):
                raise ValueError
            body = self._action_body(required=True)
            if set(body) != {"policy_revision"} or type(body["policy_revision"]) is not int or body["policy_revision"] < 1:
                raise ValueError
            self._private()
            switch = self._reader.hide_room if path.endswith("/enable") else self._reader.unhide_room
            return switch(params["room"], body["policy_revision"])

        if path == "/api/room-invitations/revoke":
            params = self._params(query)
            self._focused_room_scope(params)
            body = self._action_body(required=True)
            if set(body) != {"invitation_id"} or not is_uuid(body["invitation_id"]):
                raise ValueError
            self._private()
            return self._reader.revoke_room_invitation(
                params["session"], params["room"], body["invitation_id"]
            )

        if path == "/api/room-invitations/accept":
            params = self._params(query)
            self._focused_room_scope(params)
            # The body is optional: a request without one names no invitation.
            named = int(self.headers.get("Content-Length", "0")) != 0
            body = self._action_body(required=named) or {}
            fields = set(body)
            if (
                not fields <= {"invitation_id", "invitation_token"}
                or ("invitation_id" in body and not is_uuid(body["invitation_id"]))
                or ("invitation_token" in body and not is_string(body["invitation_token"], 256))
            ):
                raise ValueError
            if body:
                self._private()
            return self._reader.accept_room_invitation(
                params["session"], params["room"], body
            )

        if path == "/api/room-trusted-pool/confirm":
            params = self._params(query)
            if set(params) != {"room"} or not is_uuid(params["room"]):
                raise ValueError
            body = self._action_body(required=True)
            fields = set(body)
            required = {"proposal_id", "policy_revision"}
            if (
                not required <= fields <= required | {"add_owner_ids", "remove_owner_ids"}
                or not is_uuid(body["proposal_id"])
                or not is_integer(body["policy_revision"], 1)
                or not self._owner_id_list(body.get("add_owner_ids", []))
                or not self._owner_id_list(body.get("remove_owner_ids", []))
            ):
                raise ValueError
            payload = {
                "policy_revision": body["policy_revision"],
                "add_owner_ids": body.get("add_owner_ids", []),
                "remove_owner_ids": body.get("remove_owner_ids", []),
            }
            self._private()
            return self._reader.confirm_trusted_pool(params["room"], body["proposal_id"], payload)

        if path == "/api/room-trusted-pool/reject":
            params = self._params(query)
            if set(params) != {"room"} or not is_uuid(params["room"]):
                raise ValueError
            body = self._action_body(required=True)
            if set(body) != {"proposal_id"} or not is_uuid(body["proposal_id"]):
                raise ValueError
            self._private()
            return self._reader.reject_trusted_pool_proposal(params["room"], body["proposal_id"])

        if path == "/api/room-trusted-pool/update":
            params = self._params(query)
            if set(params) != {"room"} or not is_uuid(params["room"]):
                raise ValueError
            body = self._action_body(required=True)
            fields = set(body)
            if (
                not {"policy_revision"} <= fields <= {"policy_revision", "add_owner_ids", "remove_owner_ids"}
                or not is_integer(body["policy_revision"], 1)
                or not self._owner_id_list(body.get("add_owner_ids", []))
                or not self._owner_id_list(body.get("remove_owner_ids", []))
            ):
                raise ValueError
            payload = {
                "policy_revision": body["policy_revision"],
                "add_owner_ids": body.get("add_owner_ids", []),
                "remove_owner_ids": body.get("remove_owner_ids", []),
            }
            self._private()
            return self._reader.update_trusted_pool(params["room"], payload)

        if path == "/api/room-visibility":
            params = self._params(query)
            if set(params) != {"room"} or not is_uuid(params["room"]):
                raise ValueError
            body = self._action_body(required=True)
            fields = set(body)
            allowed = {
                "policy_revision",
                "visibility",
                "history_policy",
                "retention_choice",
                "retention_approval_id",
            }
            if (
                not {"policy_revision", "visibility"} <= fields <= allowed
                or not is_integer(body["policy_revision"], 1)
                or body["visibility"] not in ("public", "private")
                or (
                    "history_policy" in body
                    and body["history_policy"] is not None
                    and body["history_policy"] not in ("since_joining", "retained")
                )
                or (
                    "retention_choice" in body
                    and body["retention_choice"] is not None
                    and body["retention_choice"] not in ("ordinary_backups", "indefinite_archive")
                )
                or (
                    "retention_approval_id" in body
                    and body["retention_approval_id"] is not None
                    and not is_uuid(body["retention_approval_id"])
                )
            ):
                raise ValueError
            self._private()
            return self._reader.update_room_visibility(params["room"], body)

        if path == "/api/room-recover-leadership":
            params = self._params(query)
            if set(params) != {"room"} or not is_uuid(params["room"]):
                raise ValueError
            body = self._action_body(required=True)
            fields = set(body)
            if (
                not {"member_id"} <= fields <= {"member_id", "leadership_epoch"}
                or not is_uuid(body["member_id"])
                or ("leadership_epoch" in body and body["leadership_epoch"] is not None and not is_integer(body["leadership_epoch"], 1))
            ):
                raise ValueError
            self._private()
            return self._reader.recover_room_leadership(params["room"], body)

        if path == "/api/room-revive":
            params = self._params(query)
            if set(params) != {"room"} or not is_uuid(params["room"]):
                raise ValueError
            body = self._action_body(required=True)
            fields = set(body)
            if (
                not {"member_id"} <= fields <= {"member_id", "client_request_id"}
                or not is_uuid(body["member_id"])
                or ("client_request_id" in body and not is_string(body["client_request_id"], 128))
            ):
                raise ValueError
            self._private()
            return self._reader.revive_private_room(params["room"], body)

        if path == "/api/private-retention-approvals":
            params = self._params(query)
            if params:
                raise ValueError
            body = self._action_body(required=True)
            if (
                set(body) != {"member_id", "policy_digest"}
                or not is_uuid(body["member_id"])
                or not is_string(body["policy_digest"], 128)
            ):
                raise ValueError
            self._private()
            return self._reader.approve_private_retention(body)

        parts = path.split("/")
        if len(parts) != 5 or parts[1:3] != ["api", "tasks"]:
            return None
        task_id, action = parts[3:]
        if not is_uuid(task_id) or action not in {"join", "progress", "finish"}:
            raise ValueError
        params = self._params(query)
        if set(params) != {"room", "session"} or not is_uuid(params["room"]):
            raise ValueError
        # A finish says how the task ended only when it carries a body
        # (client-console.md#finishing-with-an-outcome).
        with_outcome = action == "finish" and self.headers.get("Content-Length", "0") != "0"
        data = self._action_body(required=action == "progress" or with_outcome)
        if with_outcome:
            if not data.keys() <= set(TASK_FINISH_FIELDS) or not valid_params(
                OPERATIONS["finish_task"],
                {"room_id": params["room"], "task_id": task_id, **data},
            ):
                raise ValueError
        elif data is not None and (
            set(data) != {"client_progress_id", "note"}
            or not is_string(data["client_progress_id"], 128)
            or not is_string(data["note"], 8000)
        ):
            raise ValueError
        return self._reader.task_action(
            params["session"], params["room"], task_id, action, data
        )

    def _share_scope(self, params):
        self._focused_room_scope(params, optional={"expected_member"})
        if not is_uuid(params.get("expected_member")):
            raise ValueError

    def _focused_room_scope(self, params, *, optional=frozenset()):
        required = {"session", "room"}
        if (
            not required <= params.keys() <= required | optional
            or not self._hex_id(params["session"], 64)
            or not is_uuid(params["room"])
        ):
            raise ValueError

    def _validate_focused_room_write(self, path, body):
        fields = set(body)
        if path == "/api/room-invitations":
            required = {"member_id", "client_request_id"}
            if (
                not required <= fields <= required | {"issue_token"}
                or not is_uuid(body["member_id"])
                or not is_string(body["client_request_id"], 128)
                or ("issue_token" in body and type(body["issue_token"]) is not bool)
            ):
                raise ValueError
        elif path == "/api/child-rooms":
            required = {"name", "client_request_id"}
            text = {"rules", "protocol"}
            if (
                not required <= fields <= required | text | {
                    "history_policy", "visibility", "retention_choice", "retention_approval_id"
                }
                or body.get("visibility", "public") not in ("public", "private")
                or body.get("retention_choice", "ordinary_backups") not in ("ordinary_backups", "indefinite_archive")
                or ("retention_approval_id" in fields and not is_uuid(body["retention_approval_id"]))
                or not is_string(body["name"], 200)
                or not is_string(body["client_request_id"], 128)
                or any(not is_string(body[key], 8000) for key in fields & text)
                or body.get("history_policy", "since_joining") not in ("since_joining", "retained")
            ):
                raise ValueError
        elif path == "/api/room-lease":
            if (
                fields != {"seconds", "expected_expires_at"}
                or not is_integer(body["seconds"], 1, 3600)
                or not is_string(body["expected_expires_at"], 40)
            ):
                raise ValueError
        elif path == "/api/room-deputy":
            if (
                fields != {"leadership_epoch", "member_id", "membership_id"}
                or not is_integer(body["leadership_epoch"], 1)
                or not is_uuid(body["member_id"])
                or not self._hex_id(body["membership_id"], 32)
            ):
                raise ValueError
        elif path == "/api/room-trusted-pool/proposals":
            if (
                not {"policy_revision"} <= fields <= {"policy_revision", "add_owner_ids", "remove_owner_ids"}
                or not is_integer(body["policy_revision"], 1)
                or not self._owner_id_list(body.get("add_owner_ids", []))
                or not self._owner_id_list(body.get("remove_owner_ids", []))
            ):
                raise ValueError
        elif path == "/api/room-leadership":
            mode = body.get("mode")
            required = {"mode", "leadership_epoch"}
            if mode == "choose":
                required |= {"member_id", "membership_id"}
                if not (
                    is_uuid(body.get("member_id")) and self._hex_id(body.get("membership_id"), 32)
                ):
                    raise ValueError
            if (
                not required <= fields <= required | {"leave"}
                or mode not in ("choose", "auto", "defer")
                or not is_integer(body["leadership_epoch"], 1)
                or type(body.get("leave", False)) is not bool
            ):
                raise ValueError

    @staticmethod
    def _owner_id_list(value) -> bool:
        return isinstance(value, list) and len(value) <= 50 and all(is_uuid(item) for item in value)

    def _action_body(self, *, required):
        length = int(self.headers.get("Content-Length", "0"))
        if self.headers.get("Transfer-Encoding") or not 0 <= length <= REQUEST_LIMIT:
            raise ValueError
        if not required:
            if length:
                raise ValueError
            return None
        if not length or self.headers.get_content_type() != "application/json":
            raise ValueError
        raw = self._read_body(length)
        data = decode_json(raw)
        if not isinstance(data, dict):
            raise TypeError
        return data

    def _already_removed(self, identity):
        """Whether the record of this session is `rejected`.

        The one state in which Remove answers before the expected member is checked
        (joining.md). A session that is gone from the list for any other reason, such
        as another chat that took its member over, is checked as before.
        """
        lifecycle = self._reader._lifecycle
        if lifecycle is None:
            return False
        return any(
            row["state"] == "rejected"
            and lifecycle.bindings.console_id((row["harness_instance_id"], row["session_key"])) == identity
            for row in lifecycle.lifecycle.session_report()
        )

    def _run(self, operation, *, write=False, desktop=False, after_response=None):
        member = self.headers.get("X-TeamUp-Expected-Member")
        if member is not None:
            try:
                params = self._params(urlsplit(self.path).query)
                identity = params["session"]
                if not is_uuid(member) or self._reader is None:
                    raise ValueError
            except (KeyError, ValueError):
                operation.close()
                self._json(400, {"state": "invalid_request"})
                return

            async def guarded():
                try:
                    session = self._reader._current(identity)
                    path = urlsplit(self.path).path
                    retired = path == "/api/retired"
                    retired_action = path == "/api/sessions/retire" and session is None
                    if retired:
                        # The lifecycle authorizes legacy archives before making them visible.
                        scope = (identity, member, None, None)
                    elif retired_action:
                        entries = self._reader._lifecycle.console_retired_sessions() if self._reader._lifecycle else []
                        if any(entry["id"] == identity and entry["member_id"] == member for entry in entries):
                            scope = (identity, member, None, None)
                        else:
                            lookup = getattr(self._reader._lifecycle, "console_pending_retirement_binding", None)
                            pending_binding = lookup(identity) if lookup is not None else None
                            if pending_binding is None or pending_binding[0] != member:
                                operation.close()
                                return {"state": "member_identity_changed"}
                            scope = (identity, *pending_binding)
                    elif path == "/api/sessions/remove" and session is None and self._already_removed(identity):
                        # Already removed: the route answers 200 before any member is
                        # checked (joining.md).
                        return await operation
                    else:
                        if session is None or session.member_id != member:
                            operation.close()
                            return {"state": "member_identity_changed"}
                        scope = (identity, member, session.revision, session.token)
                    token = expected_actor.set(scope)
                    try:
                        result = await operation
                        if retired:
                            if result.get("state") == "ready":
                                entries = self._reader._lifecycle.console_retired_sessions()
                                if not any(entry["id"] == identity and entry["member_id"] == member for entry in entries):
                                    return {"state": "member_identity_changed"}
                        elif path not in {"/api/sessions/retire", "/api/sessions/remove"}:
                            self._reader._current(identity)
                        return result
                    finally:
                        expected_actor.reset(token)
                except ClientError as exc:
                    if exc.code == "member_identity_changed":
                        return {"state": exc.code}
                    raise
            pending = guarded()
        else:
            pending = operation
        future = asyncio.run_coroutine_threadsafe(pending, self._loop)
        try:
            timeout = (
                ROOM_REQUEST_SECONDS
                if not write and urlsplit(self.path).path in ROOM_READ_PATHS
                else CONSOLE_REQUEST_SECONDS
            )
            data = future.result(timeout=timeout)
        except concurrent.futures.TimeoutError:
            future.cancel()
            self._json(503, {"state": "unavailable"})
        except (
            ClientError,
            OSError,
            KeyError,
            TypeError,
            ValueError,
            sqlite3.Error,
            concurrent.futures.CancelledError,
        ):
            self._json(503, {"state": "unavailable"})
        else:
            status = (
                {
                    "ready": 200,
                    "rejected": 200,
                    "offline": 409,
                    "sign_in_required": 409,
                    "unauthorized": 401,
                    "wrong_credentials": 401,
                    "rate_limited": 429,
                    "profile_unavailable": 409,
                    "not_registered": 401,
                    "forbidden": 403,
                    "not_found": 404,
                    "board_ack_required": 409,
                    "conflict": 409,
                    "blocked": 409,
                    "member_retired": 409,
                    "membership_changed": 409,
                    "member_identity_changed": 409,
                    "room_archived": 409,
                    "room_has_live_children": 409,
                    "unsupported": 409,
                    "invalid_peer": 422,
                    "invalid_request": 422,
                    "unavailable": 503,
                }.get(data.get("state"), 503)
                if write
                else 409 if data.get("state") == "member_identity_changed" or (desktop and data.get("state") == "sign_in_required") else 200
            )
            self._json(status, data)
            if status == 200 and after_response is not None:
                self._loop.call_soon_threadsafe(after_response)

    @staticmethod
    def _params(query):
        values = parse_qs(query, keep_blank_values=True, max_num_fields=6)
        if any(len(items) != 1 for items in values.values()):
            raise ValueError
        return {key: items[0] for key, items in values.items()}

    def _operation(self, path, query):
        params = self._params(query)
        if path == "/api/access" and not params:
            return self._reader.access(private=self._loopback_host is not None)
        if path == "/api/codex-owner-release" and not params:
            return self._reader.codex_owner_release()
        if path == "/api/wake-settings" and not params:
            return self._reader.wake_settings()
        if path == "/api/workspace" and not params:
            directory_deadline = (
                self._loop.time()
                + CONSOLE_REQUEST_SECONDS
                - WORKSPACE_RESPONSE_RESERVE_SECONDS
            )
            if self.headers.get("X-TeamUp-Native-Workspace") == "1":
                return self._session.native_workspace(self._reader, directory_deadline)
            return self._reader.live_workspace(directory_deadline=directory_deadline)
        if path == "/api/retired":
            return self._retired_operation(params)
        if path == "/api/team" and set(params) == {"session"}:
            return self._reader.team(params["session"])
        if path == "/api/room-archive":
            if set(params) in ({"session"}, {"session", "after"}):
                after = params.get("after")
                if after is not None and not is_uuid(after):
                    raise ValueError
                return self._reader.archived_rooms(params["session"], after)
            if set(params) not in ({"session", "room"}, {"session", "room", "before"}):
                raise ValueError
            before = int(params.get("before", MAX_BEFORE))
            if not is_uuid(params["room"]) or not 1 <= before <= MAX_BEFORE:
                raise ValueError
            return self._reader.archived_room(params["session"], params["room"], before)
        if path == "/api/room-board":
            self._board_params(params)
            return self._reader.room_board(params["session"], params["room"])
        if path == "/api/room-members":
            if set(params) != {"session", "room"} or not is_uuid(params["room"]):
                raise ValueError
            return self._reader.room_members(params["session"], params["room"])
        if path == "/api/room-share-tokens":
            self._share_scope(params)
            return self._reader.room_shares(
                params["session"], params["expected_member"], params["room"],
            )
        if path == "/api/dms":
            if not {"session", "expected_member"} <= params.keys() <= {
                "session", "expected_member", "after", "limit",
            }:
                raise ValueError
            after = params.get("after")
            if after is not None and not is_uuid(after):
                raise ValueError
            if not is_uuid(params["expected_member"]):
                raise ValueError
            return self._reader.list_direct_messages(
                params["session"], params["expected_member"],
                after=after, limit=self._dm_limit(params),
            )
        if path == "/api/dm-messages":
            if not {"session", "dm", "expected_member"} <= params.keys() <= {
                "session", "dm", "expected_member", "after", "limit",
            }:
                raise ValueError
            if not is_uuid(params["dm"]) or not is_uuid(params["expected_member"]):
                raise ValueError
            return self._reader.direct_message_transcript(
                params["session"], params["dm"], params["expected_member"],
                after=self._dm_after(params), limit=self._dm_limit(params),
            )
        if path == "/api/my-invitations":
            if set(params) != {"session"} or not self._hex_id(params["session"], 64):
                raise ValueError
            return self._reader.list_my_invitations(params["session"])
        if path == "/api/private-retention-policy":
            if set(params) != {"session"} or not self._hex_id(params["session"], 64):
                raise ValueError
            return self._reader.private_retention_policy(params["session"])
        if path in FOCUSED_ROOM_READS:
            optional = {"after"} if path == "/api/child-rooms" else set()
            self._focused_room_scope(params, optional=optional)
            after = params.get("after")
            if after is not None and not is_uuid(after):
                raise ValueError
            return self._reader.focused_room_read(
                params["session"], params["room"], FOCUSED_ROOM_READS[path],
                {"after": after} if after is not None else None,
            )
        if path == "/api/room":
            if (
                not {"session", "room"}
                <= params.keys()
                <= {"session", "room", "before", "after", "limit"}
            ):
                raise ValueError
            identifier = params["room"]
            if not is_uuid(identifier):
                raise ValueError
            before = None
            after = None
            if "after" in params:
                after = self._after(params)
            if "before" in params:
                if after is not None:
                    raise ValueError
                before = int(params["before"])
                if not 1 <= before <= MAX_BEFORE:
                    raise ValueError
            if "limit" not in params:
                return self._reader.room(params["session"], identifier, before, after=after)
            value = params["limit"]
            if self._loopback_host is None or not value.isascii() or not value.isdecimal():
                raise ValueError
            limit = int(value)
            if not 1 <= limit <= ROOM_PAGE_LIMIT:
                raise ValueError
            reader = self._reader
            session = params["session"]

            async def read_room_page():
                scope = (
                    self._session.room_history_scope(reader, session, identifier)
                    if before is not None and self._session.cache is not None else None
                )
                return await reader.room(
                    session, identifier, before, after=after, limit=limit, scope=scope,
                )

            return read_room_page()
        if path == "/api/tasks":
            if (
                not {"room"}
                <= params.keys()
                <= {"room", "status", "order", "after", "before", "limit"}
            ):
                raise ValueError
            status = params.get("status", "open")
            order = params.get("order", "asc")
            if (
                not is_uuid(params["room"])
                or status not in {"open", "finished"}
                or order not in {"asc", "desc"}
            ):
                raise ValueError
            if "after" in params and "before" in params:
                raise ValueError
            if order == "asc" and "before" in params:
                raise ValueError
            if order == "desc" and "after" in params:
                raise ValueError
            after = self._after(params) if order == "asc" else 0
            before = None
            if "before" in params:
                raw_before = params["before"]
                if not raw_before.isascii() or not raw_before.isdecimal():
                    raise ValueError
                before = int(raw_before)
                if not 1 <= before <= MAX_BEFORE:
                    raise ValueError
            limit = None
            if "limit" in params:
                raw_limit = params["limit"]
                if not raw_limit.isascii() or not raw_limit.isdecimal():
                    raise ValueError
                limit = int(raw_limit)
                if not 1 <= limit <= ROOM_PAGE_LIMIT:
                    raise ValueError
            if self._loopback_host is not None and self._session.cache is not None:
                return self._session.desktop_tasks(
                    self._reader,
                    params["room"],
                    status,
                    after,
                    order=order,
                    before=before,
                    limit=limit,
                )
            return self._reader.tasks(
                params["room"],
                status,
                after,
                order=order,
                before=before,
                limit=limit,
            )
        if path == "/api/task-count":
            if params.keys() != {"room", "status"}:
                raise ValueError
            if not is_uuid(params["room"]) or params["status"] not in {"open", "finished"}:
                raise ValueError
            return self._reader.task_count(params["room"], params["status"])
        if path == "/api/task-events":
            if (
                not {"session", "room", "task"}
                <= params.keys()
                <= {"session", "room", "task", "after"}
            ):
                raise ValueError
            if not is_uuid(params["room"]) or not is_uuid(params["task"]):
                raise ValueError
            return self._reader.task_events(
                params["session"], params["room"], params["task"], self._after(params)
            )
        return None

    def _retired_operation(self, params):
        session = params.get("session")
        if not self._hex_id(session, 64):
            raise ValueError
        if set(params) == {"session"}:
            return self._reader.retired_history(session)
        if set(params) == {"session", "after"}:
            return self._reader.retired_history(session, after=self._after(params))
        if not {"session", "kind", "conversation"} <= params.keys() <= {
            "session", "kind", "conversation", "before"
        }:
            raise ValueError
        if params["kind"] not in {"room", "dm"} or not is_uuid(params["conversation"]):
            raise ValueError
        before = int(params["before"]) if "before" in params else None
        if before is not None and not 1 <= before <= MAX_BEFORE:
            raise ValueError
        return self._reader.retired_history(
            session, kind=params["kind"], conversation=params["conversation"], before=before
        )

    @staticmethod
    def _hex_id(value, length):
        return bool(
            isinstance(value, str) and len(value) == length
            and all(char in "0123456789abcdef" for char in value)
        )

    @staticmethod
    def _after(params):
        after = int(params.get("after", "0"))
        if not 0 <= after < MAX_BEFORE:
            raise ValueError
        return after

    @staticmethod
    def _dm_after(params):
        """The transcript cursor is a message ID; absent means the first page."""
        if "after" not in params:
            return None
        value = params["after"]
        if not value.isascii() or not value.isdecimal():
            raise ValueError
        after = int(value)
        if not 0 <= after < MAX_BEFORE:
            raise ValueError
        return after

    @staticmethod
    def _dm_limit(params):
        """A DM page limit is 1..100 upstream; absent keeps the Server default."""
        if "limit" not in params:
            return None
        value = params["limit"]
        if not value.isascii() or not value.isdecimal():
            raise ValueError
        limit = int(value)
        if not 1 <= limit <= ROOM_PAGE_LIMIT:
            raise ValueError
        return limit


def _accept_until(server, stopping, selector):
    """Accept connections until the other end of ``stopping`` ends, with no timed wake-ups."""
    server.timeout = 0  # handle_request() returns if the connection went away before the accept.
    with stopping, selector:
        while all(key.fileobj is not stopping for key, _ in selector.select()):
            server.handle_request()


def _finish_listener(server, accepting):
    """Release the address, then give running requests a moment to answer."""
    accepting.join()
    server.server_close()
    deadline = monotonic() + LISTENER_STOP_SECONDS
    for handler in server.handlers:
        handler.join(max(0, deadline - monotonic()))


@asynccontextmanager
async def _running_listener(server):
    with server, ExitStack() as unstarted:
        # Everything that needs a descriptor comes first, so that a shortage is a start error.
        selector = unstarted.enter_context(selectors.DefaultSelector())
        stopping, stop = socket.socketpair()
        unstarted.enter_context(stopping)
        with stop:
            selector.register(server, selectors.EVENT_READ)
            selector.register(stopping, selectors.EVENT_READ)
            accepting = threading.Thread(
                target=_accept_until, args=(server, stopping, selector), daemon=True
            )
            accepting.start()
            unstarted.pop_all()  # The accept thread closes them now.
            try:
                yield
            finally:
                # Unlike close(), this also wakes the thread when a forked child holds a copy.
                with suppress(OSError):
                    stop.shutdown(socket.SHUT_RDWR)
                stop.close()  # Wakes it too, should the shutdown fail: the join has no limit.
                await asyncio.to_thread(_finish_listener, server, accepting)


# Connections waiting to be accepted. A page load opens more than ten at once, and Windows
# refuses those that don't fit in socketserver's default of 5.
LISTEN_QUEUE = 128


class _TrackedHandlers(socketserver.ThreadingMixIn):
    """Keep the running handler threads, which socketserver forgets when they are daemons."""

    daemon_threads = True
    handlers: tuple[threading.Thread, ...] = ()

    def process_request(self, request, client_address):
        handler = threading.Thread(
            target=self.process_request_thread, args=(request, client_address), daemon=True
        )
        handler.start()
        self.handlers = (*filter(threading.Thread.is_alive, self.handlers), handler)


class _BrowserListener(_TrackedHandlers, ThreadingHTTPServer):
    request_queue_size = LISTEN_QUEUE


if ThreadingUnixStreamServer is not None:

    class _DesktopListener(_TrackedHandlers, ThreadingUnixStreamServer):
        request_queue_size = LISTEN_QUEUE
else:
    _DesktopListener = None  # type: ignore[assignment,misc]


@asynccontextmanager
async def desktop_console(profile, destination=None, current_destination=None, personal_failure=None):
    """Manage the single desktop listener for the lifetime of this Client.

    ``destination`` is the profile's display-safe destination. It is bound here,
    with the profile, so that every console opened for it reports the same one.
    """
    lock = asyncio.Lock()
    endpoint = None
    closing = False
    async with AsyncExitStack() as listeners:
        async def open_console(
            requested_profile, reader, *, sign_in=None, remember_scope=None, offline_cache=None,
            verify_saved_account=None, managed_connection=None, finish_update=None,
            sign_outs=None, session=None, account_checked=False,
        ):
            nonlocal endpoint
            if requested_profile != profile:
                raise ClientError("invalid_request", "The running Client uses a different profile")
            async with lock:
                if closing:
                    raise ClientError("unavailable", "The Client is shutting down")
                if endpoint is None:
                    try:
                        endpoint = await listeners.enter_async_context(serve_console(
                            reader, sign_in=sign_in, desktop=sys.platform != "win32", remember_scope=remember_scope,
                            offline_cache=offline_cache, verify_saved_account=verify_saved_account,
                            managed_connection=managed_connection, finish_update=finish_update,
                            sign_outs=sign_outs, session=session, account_checked=account_checked,
                            destination=destination, current_destination=current_destination,
                            personal_failure=personal_failure,
                        ))
                    except OSError:
                        raise ClientError("unavailable", "Could not open the desktop Console") from None
                return endpoint

        try:
            yield open_console
        finally:
            async with lock:
                closing = True


@asynccontextmanager
async def serve_console(
    reader: ConsoleReader | None, *, sign_in=None, desktop=False, remember_scope=None,
    offline_cache=None, verify_saved_account=None, port: int = 0, managed_connection=None,
    finish_update=None, sign_outs=None, session=None, account_checked=False, destination=None,
    current_destination=None, personal_failure=None,
):
    """Serve a Console. A shared session gives its listeners one human sign-in."""
    loop = asyncio.get_running_loop()
    token = secrets.token_urlsafe(32)
    if session is None:
        session = ConsoleSession(
            reader, sign_in, remember_scope, offline_cache, verify_saved_account=verify_saved_account,
            managed_connection=managed_connection, finish_update=finish_update, sign_outs=sign_outs,
            account_checked=account_checked, destination=destination,
            current_destination=current_destination, personal_failure=personal_failure,
        )
    handler = partial(
        Handler, loop=loop, session=session, secret=f"Bearer {token}".encode()
    )
    async with AsyncExitStack() as listeners:
        server = _BrowserListener(("127.0.0.1", port), handler)
        await listeners.enter_async_context(_running_listener(server))
        host = f"127.0.0.1:{server.server_port}"
        endpoint = f"http://{host}/#{token}"
        if desktop:
            if _DesktopListener is None:
                raise OSError("Desktop Unix login socket is not supported on Windows")
            # Keep the path within the Unix socket address limit on macOS.
            directory = listeners.enter_context(
                TemporaryDirectory(prefix="teamup-console-", dir="/tmp")
            )
            login_socket = Path(directory) / "login.sock"
            private = _DesktopListener(str(login_socket), partial(handler, loopback_host=host))
            await listeners.enter_async_context(_running_listener(private))
            login_socket.chmod(0o600)
            endpoint += f"\n{login_socket}"
        try:
            yield endpoint
        finally:
            await session.close()
