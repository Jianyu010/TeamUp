"""Local, authenticated control path for one owner-designated collaboration host."""

import asyncio
import sqlite3
from contextlib import asynccontextmanager, suppress
from contextvars import copy_context
from datetime import UTC, datetime

from teamup_core import Collaboration, CollaborationError, JournalError, Presence

from . import _authority_inbox, _authority_rooms
from ._authority_projection import RETRY_BASE_SECONDS
from ._protocol import is_integer, is_secret, is_string, is_uuid
from ._upstream import ERROR_MESSAGES, unavailable
from .communication import ProviderError
from .ipc import ClientError, refusal_reason


def _require(condition):
    if not condition:
        raise CollaborationError("invalid_request")


def _flags(values, *keys):
    _require(values.keys() <= set(keys))
    _require(all(type(v) is bool or v in ("true", "false") for v in values.values()))
    return {key: v is True or v == "true" for key, v in values.items()}


def _error(code, member_auth=True, reason=None):
    if member_auth and code in ("unauthorized", "session_expired", "session_revoked"):
        return ClientError(
            "not_registered", "This binding has not registered with TeamUp"
        )
    return ClientError(
        code,
        ERROR_MESSAGES.get(code, "Local authority rejected the request"),
        reason=refusal_reason(reason),
    )


def _binding(body, *, enroll=False, owner=False):
    required = {"harness_instance_id", "session_key", "member_token"}
    flags = set() if enroll else {"force", "connect_wake"}
    if owner or enroll:
        flags.add("binding_pinned")
    if owner:
        flags.add("owner_override")
    fields = {"name", "description", "role_description"} if enroll else set()
    _require(required <= body.keys() <= required | flags | fields)
    _require(
        all(is_string(body[k], 128) for k in ("session_key", "harness_instance_id"))
    )
    _require(is_secret(body["member_token"]))
    _require(all(type(body[k]) is bool for k in flags & body.keys()))
    _require(
        all(
            is_string(body[k], 160 if k == "description" else 200)
            for k in fields & body.keys()
        )
    )


def _reachability(body):
    if not body:
        return None
    _require(body.keys() == {"reachability"})
    report = body["reachability"]
    _require(isinstance(report, dict) and report.keys() == {"state", "rooms"})
    _require(
        report["state"]
        in ("ready", "disabled", "no_driver", "restricted", "failing", "polling")
    )
    rooms = report["rooms"]
    if rooms is None:
        return report.copy()
    _require(isinstance(rooms, list) and len(rooms) <= 500 and all(map(is_uuid, rooms)))
    canonical = [r.lower() for r in rooms]
    _require(len(set(canonical)) == len(canonical))
    return {**report, "rooms": canonical}


def _members(core, method, path, token, data, secure_private):
    match method, path.split("/")[1:]:
        case "POST", ["auth", "session", "renew"]:
            _require(
                data.keys() == {"renewal_secret"} and is_secret(data["renewal_secret"])
            )
            return core.renew_account_session(token, data["renewal_secret"])
        case "GET", ["auth", "capabilities"]:
            return core.account_capabilities(
                token, **_flags(data, "include_owner", "include_session_status")
            )
        case "GET", ["account", "members"]:
            _require(not data)
            return core.list_account_members(token)
        case "POST", ["members"]:
            _binding(data, enroll=True)
            return core.enroll(token, **data)
        case "GET", ["members", "me"]:
            flags = _flags(
                data,
                "include_owner",
                "include_binding",
                "include_wake_batches",
                "include_dm_index",
            )
            if not secure_private and flags.get("include_dm_index"):
                raise CollaborationError("private_transport_unavailable")
            return core.get_member(token, **flags)
        case "GET", ["members"]:
            _require(
                data.keys() <= {"q"}
                and is_string(data.get("q", ""), 200, require_content=False)
            )
            return {"members": core.search_members(token, data.get("q", ""))}
        case "POST", ["members", "me", "release"]:
            _require(
                data.keys() == {"member_token"} and is_secret(data["member_token"])
            )
            return core.release_member_binding(token, data["member_token"])
        case "POST", ["account", "members", mid, "release"] if is_uuid(mid):
            _require(
                {"binding_epoch"} <= data.keys() <= {"binding_epoch", "owner_override"}
            )
            _require(
                is_integer(data["binding_epoch"], 1)
                and type(data.get("owner_override", False)) is bool
            )
            return core.owner_release_member_binding(token, mid.lower(), **data)
        case "POST", ["members", mid, "bind"] if is_uuid(mid):
            _binding(data)
            return core.bind_member(token, mid.lower(), **data)
        case "POST", ["account", "members", mid, "bind"] if is_uuid(mid):
            _binding(data, owner=True)
            return core.bind_member(token, mid.lower(), owner_action=True, **data)
        case "POST", ["members", "me", "wake"]:
            _require(data.keys() == {"connected"} and type(data["connected"]) is bool)
            return core.set_member_wake(token, data["connected"])
        case "GET", ["members", "me", "displacement"]:
            _require(not data)
            return core.member_displacement(token)
        case ("GET", ["members", "me", "retirement"]) | (
            "POST",
            ["members", "me", "retire"],
        ):
            if data:
                _require(data.keys() == {"expected_member_id", "server_generation"})
                _require(
                    is_uuid(data["expected_member_id"])
                    and is_string(data["server_generation"], 128)
                )
            operation = core.member_retirement if method == "GET" else core.retire_self
            return operation(token, **data)
        case "PATCH", ["members", mid] if is_uuid(mid):
            _require(
                data.keys() == {"role_description"}
                and is_string(data["role_description"], 200)
            )
            return core.rename_member(token, mid.lower(), data["role_description"])
        case "POST", ["members", mid, "retire"] if is_uuid(mid):
            _require(
                not data
                or data.keys() == {"server_generation"}
                and is_string(data["server_generation"], 128)
            )
            return core.retire_member(token, mid.lower(), **data)
        case "GET", ["members", mid, "archive"] if is_uuid(mid):
            _require(not data)
            if not secure_private:
                raise CollaborationError("private_transport_unavailable")
            return core.list_retired_conversations(token, mid.lower())
        case "GET", ["members", mid, "archive", kind, cid, "messages"] if is_uuid(
            mid
        ) and is_uuid(cid):
            _require(data.keys() <= {"before", "limit"} and kind in ("room", "dm"))
            if not secure_private:
                raise CollaborationError("private_transport_unavailable")
            _require(
                is_integer(data.get("limit", 50), 1, 100)
                and is_integer(data.get("before", 1), 1, 2**63 - 1)
            )
            return core.retired_history(
                token,
                mid.lower(),
                kind,
                cid.lower(),
                data.get("before"),
                data.get("limit", 50),
            )
    return None


class LocalAuthorityUpstream:
    """Keep the ordinary Client pipeline and use authenticated in-process calls."""

    def __init__(
        self, core: Collaboration, *, secure_private: bool = True, projection=None
    ):
        if type(secure_private) is not bool:
            raise ValueError("Expected boolean secure_private")
        if not secure_private:
            try:
                core.require_public_rooms_only()
            except CollaborationError as exc:
                raise _error(exc.code, reason=exc.reason) from None
        self.public_rooms_only = not secure_private
        self.server_socket = None
        self._core = core
        self._secure_private = secure_private
        self._projection = projection
        self._presence = Presence(core)
        self._closing = False
        self._active: set[asyncio.Future] = set()
        self._reconcile_task: asyncio.Task | None = None
        self._retry_interval: float | None = None
        # Set once the startup reconciliation pass has finished, cancelled or not.
        self.startup_complete = asyncio.Event()

    async def start_reconciliation(
        self, *, _test_retry_interval: float | None = None
    ) -> None:
        """Host-owned startup check and retry timer. Reconciliation-only.

        `_test_retry_interval` is test-only. It replaces the backoff and any
        provider delay, so no production caller may pass it.
        """
        if self._projection is None or self._reconcile_task is not None:
            return
        self._retry_interval = _test_retry_interval
        self._reconcile_task = asyncio.create_task(self._reconcile_loop())

    async def reconciliation_tick(self) -> dict | None:
        """One reconciliation-only pass. It never posts and never waits for the lock."""
        if self._projection is None or self._closing:
            return None
        if self._projection.status()["pending"] is None or self._projection.busy:
            # Coalesce timer reads; a foreground request keeps its own pass.
            return None
        return await self._projection.flush(post=False)

    def _retry_wait(self) -> float:
        if self._retry_interval is not None:
            return self._retry_interval
        status = self._projection.status()
        moment = status.get("next_retry_at")
        if isinstance(moment, str):
            try:
                due = datetime.fromisoformat(moment)
            except ValueError:
                return RETRY_BASE_SECONDS
            return max(0.5, (due - datetime.now(UTC)).total_seconds())
        return RETRY_BASE_SECONDS

    async def _reconcile_loop(self) -> None:
        first = True
        while not self._closing:
            try:
                await self.reconciliation_tick()
            except asyncio.CancelledError:
                raise
            except (ProviderError, OSError, sqlite3.Error):
                pass
            finally:
                if first:
                    self.startup_complete.set()
                    first = False
            await asyncio.sleep(self._retry_wait() if self._projection else RETRY_BASE_SECONDS)

    def _finished(self, future):
        self._active.discard(future)
        if not future.cancelled():
            # The request may already have disconnected.
            future.exception()

    def _track(self, future):
        self._active.add(future)
        future.add_done_callback(self._finished)
        return asyncio.shield(future)

    def _submit(self, operation, *args):
        if self._closing:
            raise unavailable()
        # Track the executor future itself. Cancelling a to_thread Task would
        # finish the Task while its SQLite transaction could still be running.
        loop = asyncio.get_running_loop()
        return self._track(
            loop.run_in_executor(None, copy_context().run, operation, *args)
        )

    async def close(self) -> None:
        """Seal admission and retain the installation lock until all writers stop."""
        self._closing = True
        task, self._reconcile_task = self._reconcile_task, None
        if task is not None:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        self.startup_complete.set()
        if not self._active:
            return
        pending = asyncio.gather(*self._active, return_exceptions=True)
        cancelled = False
        while not pending.done():
            try:
                await asyncio.shield(pending)
            except asyncio.CancelledError:
                cancelled = True
        if cancelled:
            raise asyncio.CancelledError

    def _dispatch(self, method, path, token, query, body):
        _require(
            method in ("GET", "POST", "PATCH")
            and is_string(path)
            and path.startswith("/")
        )
        _require(isinstance(query, dict) and isinstance(body, dict))
        if method == "POST" and path.startswith("/rooms/") and path.endswith("/leave"):
            _require(not body and len(path.split("/")) == 4)
        else:
            _require(not (body if method == "GET" else query))
        if method == "GET" and path == "/version":
            _require(not query)
            return {"version": None}
        if not is_secret(token):
            raise CollaborationError("unauthorized")
        if method == "GET" and path == "/sync/capabilities":
            _require(not query)
            return self._core.sync_capabilities(token)
        if method == "POST" and path == "/presence/heartbeat":
            report = _reachability(body)
            self._core.record_leadership_heartbeat(token, report)
            return self._presence.heartbeat(token, report)
        if method == "GET" and path == "/presence":
            _require(not query)
            return self._presence.snapshot(token)
        if path.startswith(("/members", "/account/members", "/auth/")):
            result = _members(
                self._core,
                method,
                path,
                token,
                query if method == "GET" else body,
                self._secure_private,
            )
            if result is not None:
                return result
        for dispatch in (_authority_inbox.request, _authority_rooms.request):
            result = dispatch(
                self._core,
                method,
                path,
                token,
                query=query,
                body=body,
                secure_private=self._secure_private,
            )
            if result is not None:
                return result
        raise CollaborationError("not_found")

    async def request(
        self,
        method,
        path,
        token=None,
        *,
        query=None,
        body=None,
        member_auth=True,
        required_renewal=False,
    ):
        try:
            result = await self._submit(
                self._dispatch,
                method,
                path,
                token,
                {} if query is None else query,
                {} if body is None else body,
            )
        except CollaborationError as exc:
            raise _error(exc.code, member_auth, exc.reason) from None
        except (JournalError, sqlite3.Error, OSError):
            raise unavailable() from None
        except (TypeError, ValueError, OverflowError):
            raise _error("invalid_request") from None
        if not self._closing and self._projection is not None and method == "POST":
            room = self._projection.room_id
            if path == f"/rooms/{room}/messages" or (
                path == "/room-commands"
                and body
                and body.get("kind") == "send_message"
                and body.get("room_id") == room
            ):
                try:
                    # The mapped send keeps posting authority; a timer never does.
                    await self._track(asyncio.create_task(self._projection.flush()))
                except (OSError, sqlite3.Error):
                    # Local room mutation is durable. Recovery uses the projection cursor.
                    pass
        return result

    @asynccontextmanager
    async def events(self, token):
        if not is_secret(token):
            raise _error("unauthorized")
        loop = asyncio.get_running_loop()
        changed = asyncio.Event()
        try:
            subscribe = await self._submit(self._core.inbox_changes, token)
        except CollaborationError as exc:
            raise _error(exc.code, reason=exc.reason) from None
        except (JournalError, sqlite3.Error, OSError):
            raise unavailable() from None

        async def signals():
            yield ": ready"
            yield ""
            deadline = loop.time() + 15
            while True:
                try:
                    await asyncio.wait_for(changed.wait(), timeout=1)
                except TimeoutError:
                    pass
                # Recheck authorization even on an idle stream. A binding can
                # be retired or displaced after the subscription was opened.
                await self.request("GET", "/members/me", token)
                if changed.is_set():
                    changed.clear()
                    yield "event: inbox_changed"
                    yield "data: {}"
                elif loop.time() >= deadline:
                    yield ": keepalive"
                else:
                    continue
                yield ""
                deadline = loop.time() + 15

        with subscribe(lambda: loop.call_soon_threadsafe(changed.set)):
            await self.request("GET", "/members/me", token)
            yield signals()
