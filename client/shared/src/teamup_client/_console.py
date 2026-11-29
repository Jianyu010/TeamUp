"""Optional, process-bound loopback web listener for the TeamUp Client."""

import asyncio
import concurrent.futures
import hmac
import json
import re
import secrets
import sqlite3
import threading
from contextlib import AsyncExitStack, asynccontextmanager
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from pathlib import Path
from socketserver import ThreadingUnixStreamServer
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs, urlencode, urlsplit

from ._config import ConfigError
from ._console_cache import OFFLINE_VIEWS
from ._console_data import MAX_BEFORE, ConsoleReader
from ._local import LocalError
from ._protocol import REQUEST_LIMIT, decode_json, is_integer, is_string, is_uuid
from .ipc import ClientError

CONSOLE_REQUEST_SECONDS = 18
CONSOLE_LOGIN_SECONDS = 15
WORKSPACE_RESPONSE_RESERVE_SECONDS = 0.5
STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/console.css": ("console.css", "text/css; charset=utf-8"),
    "/console.js": ("console.js", "text/javascript; charset=utf-8"),
    "/console-history.mjs": ("console-history.mjs", "text/javascript; charset=utf-8"),
    "/console-sessions.mjs": ("console-sessions.mjs", "text/javascript; charset=utf-8"),
    "/console-members.js": ("console-members.js", "text/javascript; charset=utf-8"),
    "/console-board.js": ("console-board.js", "text/javascript; charset=utf-8"),
    "/console-tasks.js": ("console-tasks.js", "text/javascript; charset=utf-8"),
    "/console-sessions.js": ("console-sessions.js", "text/javascript; charset=utf-8"),
    "/console-focused-rooms.mjs": ("console-focused-rooms.mjs", "text/javascript; charset=utf-8"),
    "/jet-pair.png": ("jet-pair.png", "image/png"),
}
FOCUSED_ROOM_READS = {
    "/api/child-rooms": "children",
    "/api/room-leadership": "leadership/candidates",
}
FOCUSED_ROOM_WRITES = {
    "/api/child-rooms": "children",
    "/api/room-invitations": "invitations",
    "/api/room-lease": "lease/extend",
    "/api/room-leadership": "leadership/handoff",
}
CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; "
    "connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'"
)


class ConsoleSession:
    def __init__(self, reader, sign_in, remember_scope, offline_cache=None):
        self.reader = reader
        self.remember_scope = remember_scope
        self._sign_in = sign_in
        self._lock = asyncio.Lock()
        self._login_task = None
        self.cache = offline_cache
        self.connection = "live" if reader is not None else "connecting"
        self._account = None
        self._scopes = None
        self._view_revision = 0
        self._renew_offline = False
        self._needs_reauthentication = False
        self._sync = None

    def status(self):
        return {"state": "ready" if self.reader is not None else "sign_in_required"}

    async def login(
        self, username, password, *, private=False, remember_scope=None,
        remember_offline=False, grant=None,
    ):
        async with self._lock:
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
            try:
                async with asyncio.timeout(CONSOLE_LOGIN_SECONDS):
                    authenticated = await self._sign_in(username, password, remember_scope)
                    if self.cache is None:
                        reader, authenticated_scope = authenticated
                    else:
                        reader, authenticated_scope, profile_credential = authenticated
                        owner = await reader.verify_console_account()
            except ClientError as error:
                if error.code in {"unauthorized", "invalid_request"}:
                    if self.cache and remember_scope is not None and grant is not None:
                        self.cache.forget(grant)
                    return {"state": "wrong_credentials"}
                if error.code == "rate_limited":
                    return {"state": "rate_limited"}
                return {"state": "unavailable"}
            except ConfigError:
                if self.cache and grant is not None:
                    self.cache.forget(grant)
                return {"state": "profile_unavailable"}
            except (LocalError, OSError, sqlite3.Error):
                return {"state": "unavailable"}
            finally:
                self._login_task = None
            self.reader = reader
            result = self.status()
            if self.cache:
                self._account = owner
                self._needs_reauthentication = False
                self._renew_offline = False
                self.connection = "updating"
                self._view_revision += 1
                if private and remember_offline and owner and authenticated_scope == self.remember_scope:
                    result["offline_grant"] = self.cache.issue(
                        authenticated_scope, owner, grant, profile_credential=profile_credential,
                    )
                    self._renew_offline = True
                else:
                    self.cache.forget()
            if private:
                result["authenticated_scope"] = authenticated_scope
            return result

    def _cached_view(self, path, query, grant):
        admission = self.cache.admission(grant, self.remember_scope)
        if admission is None:
            if path == "/api/workspace" and self.reader is not None and self.connection == "updating":
                return {"rooms": [], "sessions": [], "connection": "updating"}
            return {
                "state": "sign_in_required",
                **({"reauthenticate": True} if path == "/api/workspace" and self._needs_reauthentication else {}),
            }
        result = self.cache.view(grant, self.remember_scope, path, query)
        if path == "/api/workspace":
            return {
                **(result or {"rooms": [], "sessions": []}),
                "connection": self.connection,
                "last_synced_at": self.cache.last_synced_at(),
                "offline_expires_at": admission[1],
            }
        return result or {"state": "unavailable"}

    async def _check_account(self, reader):
        try:
            async with asyncio.timeout(4):
                owner = await reader.verify_console_account()
            if reader is not self.reader:
                return False
            if owner != self._account:
                raise ClientError("unauthorized", "Console account changed")
        except ClientError as error:
            if reader is self.reader:
                self.connection = "connecting"
                self._view_revision += 1
                if error.code in {"unauthorized", "forbidden"}:
                    self.reader = None
                    self._needs_reauthentication = True
                    self.cache.forget()
            return False
        except (TimeoutError, OSError):
            if reader is self.reader:
                self.connection = "connecting"
                self._view_revision += 1
            return False
        return True

    async def _refresh_desktop_workspace(self, reader):
        if not await self._check_account(reader):
            return None
        revision = self._view_revision
        snapshot = await reader.workspace(
            directory_deadline=asyncio.get_running_loop().time() + 10
        )
        if reader is not self.reader or revision != self._view_revision:
            return None
        if any(item["state"] == "unavailable" for item in snapshot["sessions"]):
            self.connection = "connecting"
            self._view_revision += 1
            return None
        scopes = {
            (room["id"], join["session"], join.get("membership_id"),
             join.get("acknowledged"), join.get("current"))
            for room in snapshot["rooms"] for join in room["memberships"]
        }
        reset = self.connection != "live" or self._scopes != scopes
        if reset:
            self._view_revision += 1
        self._scopes = scopes
        self.cache.commit_workspace(snapshot, reset=reset, renew=self._renew_offline)
        self._renew_offline = False
        self.connection = "live"
        return {**snapshot, "connection": "live"}

    async def desktop_workspace(self, grant):
        reader = self.reader
        if reader is None:
            return self._cached_view("/api/workspace", "", grant)
        if self._sync is None:
            if self.connection == "updating":
                snapshot = self._cached_view("/api/workspace", "", grant)
                self._sync = asyncio.create_task(self._refresh_desktop_workspace(reader))
                return snapshot
            if self.connection == "connecting":
                if not await self._check_account(reader):
                    return self._cached_view("/api/workspace", "", grant)
                self.connection = "updating"
                return await self.desktop_workspace(grant)
            self._sync = asyncio.create_task(self._refresh_desktop_workspace(reader))
        task = self._sync
        try:
            snapshot = await asyncio.shield(task)
        finally:
            if task.done() and self._sync is task:
                self._sync = None
        return snapshot or self._cached_view("/api/workspace", "", grant)

    async def desktop_read(self, reader, path, query, grant, operation):
        if self.connection != "live" or reader is None or reader is not self.reader:
            if operation is not None:
                operation.close()
            return self._cached_view(path, query, grant)
        if operation is None:
            return {"state": "not_found"}
        revision = self._view_revision
        snapshot = await operation
        if self.reader is not reader:
            return {"state": "sign_in_required"}
        if self.connection != "live":
            return self._cached_view(path, query, grant)
        if self._view_revision != revision:
            return {"state": "unavailable"}
        if path in OFFLINE_VIEWS:
            if snapshot.get("state") == "ready":
                self.cache.save(path, query, snapshot)
            else:
                denied = snapshot.get("state") in {
                    "unauthorized", "not_found", "board_ack_required", "membership_changed",
                    "room_archived", "member_identity_changed", "member_retired",
                    "not_registered", "forbidden",
                }
                room = parse_qs(query).get("room", [None])[0] if denied else None
                if room is not None:
                    self._view_revision += 1
                self.cache.discard(path, query, room=room)
        return snapshot

    async def desktop_write(self, reader, operation):
        try:
            if (
                self.connection == "live" and reader is self.reader
                and await self._check_account(reader) and self.connection == "live"
            ):
                return await operation
            return {"state": "offline"}
        finally:
            operation.close()

    async def forget_offline(self, grant):
        async with self._lock:
            self.cache.forget(grant)
        return {"state": "ready"}

    async def close(self):
        self._sign_in = None
        if self._sync is not None:
            self._sync.cancel()
            await asyncio.gather(self._sync, return_exceptions=True)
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
        super().__init__(*args, **kwargs)

    def log_message(self, *_args):
        pass

    def setup(self):
        self.request.settimeout(6)
        super().setup()

    def _respond(self, status, content_type, data):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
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

    def _json(self, status, document):
        self._respond(
            status, "application/json; charset=utf-8", json.dumps(document).encode()
        )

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
        if target.path == "/api/login" and not target.query:
            status = self._session.status()
            if self._loopback_host is not None:
                status["remember_scope"] = self._session.remember_scope
                if self._session.cache is not None:
                    status["offline_supported"] = True
            self._json(200, status)
            return
        if self._loopback_host is not None and self._session.cache is not None:
            try:
                params = self._params(target.query)
                grant = self.headers.get("X-TeamUp-Offline-Grant")
                if target.path == "/api/workspace" and not params:
                    self._run(self._session.desktop_workspace(grant), desktop=True)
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
            self._json(409, {"state": "sign_in_required"})
            return
        try:
            operation = self._operation(target.path, target.query)
        except (ValueError, KeyError):
            self._json(400, {"state": "invalid_request"})
            return
        if operation is None:
            self._json(404, {"state": "not_found"})
            return
        self._run(operation)

    def do_POST(self):
        if not self._origin_allowed(write=True):
            self._json(403, {"state": "forbidden"})
            return
        if not self._authorized():
            self._json(401, {"state": "unauthorized"})
            return
        try:
            target = urlsplit(self.path)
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
            elif target.path == "/api/offline-forget" and self._loopback_host is not None and self._session.cache is not None and not target.query:
                grant = self.headers.get("X-TeamUp-Offline-Grant")
                operation = self._session.forget_offline(grant)
            elif self._reader is None:
                self._json(409, {"state": "sign_in_required"})
                return
            else:
                operation = self._write_operation(target.path, target.query)
                if operation is not None and self._session.cache is not None:
                    operation = self._session.desktop_write(self._reader, operation)
        except (KeyError, TypeError, ValueError, RecursionError, OSError):
            self._json(400, {"state": "invalid_request"})
            return
        if operation is None:
            self._json(404, {"state": "not_found"})
            return
        self._run(operation, write=True)

    def _write_operation(self, path, query):
        if path == "/api/admin/session" and self._loopback_host is not None:
            if query:
                raise ValueError
            self._action_body(required=False)
            return self._reader.admin_session()

        if path == "/api/wake-settings":
            body = self._action_body(required=True)
            if query or set(body) != {"enabled"} or type(body["enabled"]) is not bool:
                raise ValueError
            return self._reader.wake_settings(body["enabled"])

        if path in {"/api/sessions/leave", "/api/sessions/retire"}:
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
            return self._reader.session_action(params["session"], room_id, membership_id)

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
            if set(params) != {"room", "session"} or not is_uuid(params["room"]):
                raise ValueError
            draft = self._action_body(required=True)
            if (
                set(draft) != {"version", "rules", "protocol"}
                or not is_integer(draft["version"], 1)
                or not is_string(draft["rules"], 8000)
                or not is_string(draft["protocol"], 8000)
            ):
                raise ValueError
            return self._reader.room_board(params["session"], params["room"], draft)

        if path in FOCUSED_ROOM_WRITES:
            params = self._params(query)
            self._focused_room_scope(params)
            body = self._action_body(required=True)
            self._validate_focused_room_write(path, body)
            return self._reader.focused_room_write(
                params["session"], params["room"], FOCUSED_ROOM_WRITES[path], body
            )

        parts = path.split("/")
        if len(parts) != 5 or parts[1:3] != ["api", "tasks"]:
            return None
        task_id, action = parts[3:]
        if not is_uuid(task_id) or action not in {"join", "progress", "finish"}:
            raise ValueError
        params = self._params(query)
        if set(params) != {"room", "session"} or not is_uuid(params["room"]):
            raise ValueError
        data = self._action_body(required=action == "progress")
        if data is not None and (
            set(data) != {"client_progress_id", "note"}
            or not is_string(data["client_progress_id"], 128)
            or not is_string(data["note"], 8000)
        ):
            raise ValueError
        return self._reader.task_action(
            params["session"], params["room"], task_id, action, data
        )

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
            if (
                fields != {"member_id", "client_request_id"}
                or not is_uuid(body["member_id"])
                or not is_string(body["client_request_id"], 128)
            ):
                raise ValueError
        elif path == "/api/child-rooms":
            required = {"name", "client_request_id"}
            text = {"rules", "protocol"}
            if (
                not required <= fields <= required | text | {"history_policy"}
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
        data = decode_json(self.rfile.read(length))
        if not isinstance(data, dict):
            raise TypeError
        return data

    def _run(self, operation, *, write=False, desktop=False):
        future = asyncio.run_coroutine_threadsafe(operation, self._loop)
        try:
            data = future.result(timeout=CONSOLE_REQUEST_SECONDS)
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
                    "offline": 409,
                    "unauthorized": 401,
                    "wrong_credentials": 401,
                    "rate_limited": 429,
                    "profile_unavailable": 409,
                    "not_registered": 401,
                    "forbidden": 403,
                    "not_found": 404,
                    "board_ack_required": 409,
                    "conflict": 409,
                    "member_retired": 409,
                    "membership_changed": 409,
                    "room_archived": 409,
                    "room_has_live_children": 409,
                    "invalid_peer": 422,
                    "invalid_request": 422,
                    "unavailable": 503,
                }.get(data.get("state"), 503)
                if write
                else 409 if desktop and data.get("state") == "sign_in_required" else 200
            )
            self._json(status, data)

    @staticmethod
    def _params(query):
        values = parse_qs(query, keep_blank_values=True, max_num_fields=4)
        if any(len(items) != 1 for items in values.values()):
            raise ValueError
        return {key: items[0] for key, items in values.items()}

    def _operation(self, path, query):
        params = self._params(query)
        if path == "/api/access" and not params:
            return self._reader.access(private=self._loopback_host is not None)
        if path == "/api/wake-settings" and not params:
            return self._reader.wake_settings()
        if path == "/api/versions":
            if params:
                raise ValueError
            return self._reader.versions()
        if path == "/api/workspace" and not params:
            directory_deadline = (
                self._loop.time()
                + CONSOLE_REQUEST_SECONDS
                - WORKSPACE_RESPONSE_RESERVE_SECONDS
            )
            return self._reader.workspace(directory_deadline=directory_deadline)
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
            if set(params) != {"session", "room"} or not is_uuid(params["room"]):
                raise ValueError
            return self._reader.room_board(params["session"], params["room"])
        if path == "/api/room-members":
            if set(params) != {"session", "room"} or not is_uuid(params["room"]):
                raise ValueError
            return self._reader.room_members(params["session"], params["room"])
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
                <= {"session", "room", "before", "after"}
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
            return self._reader.room(params["session"], identifier, before, after=after)
        if path == "/api/tasks":
            if not {"room"} <= params.keys() <= {"room", "status", "after"}:
                raise ValueError
            status = params.get("status", "open")
            if not is_uuid(params["room"]) or status not in {"open", "finished"}:
                raise ValueError
            return self._reader.tasks(params["room"], status, self._after(params))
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


@asynccontextmanager
async def _running_listener(server):
    with server:
        thread = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.15}, daemon=True
        )
        thread.start()
        try:
            yield
        finally:
            await asyncio.to_thread(server.shutdown)
            await asyncio.to_thread(thread.join)


class _DesktopListener(ThreadingUnixStreamServer):
    daemon_threads = True


@asynccontextmanager
async def desktop_console(profile):
    """Manage the single desktop listener for the lifetime of this Client."""
    lock = asyncio.Lock()
    endpoint = None
    closing = False
    async with AsyncExitStack() as listeners:
        async def open_console(
            requested_profile, reader, *, sign_in=None, remember_scope=None, offline_cache=None,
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
                            reader, sign_in=sign_in, desktop=True, remember_scope=remember_scope,
                            offline_cache=offline_cache,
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
    reader: ConsoleReader | None, *, sign_in=None, desktop=False, remember_scope=None, offline_cache=None
):
    loop = asyncio.get_running_loop()
    token = secrets.token_urlsafe(32)
    session = ConsoleSession(reader, sign_in, remember_scope, offline_cache)
    handler = partial(
        Handler, loop=loop, session=session, secret=f"Bearer {token}".encode()
    )
    async with AsyncExitStack() as listeners:
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        await listeners.enter_async_context(_running_listener(server))
        host = f"127.0.0.1:{server.server_port}"
        endpoint = f"http://{host}/#{token}"
        if desktop:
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
