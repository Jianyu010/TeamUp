import asyncio
import re
import sys
from collections.abc import Awaitable
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager
from secrets import token_urlsafe
from time import monotonic
from typing import Any, Protocol

import anyio
import httpcore
import httpx

from ._failure import SERVER_UNAVAILABLE, exchange_step, transport_failure
from ._local import LocalError, private_forward_socket, server_socket_refusal
from ._protocol import decode_json, is_integer, is_secret, is_string
from .ipc import ClientError, refusal_reason


class Request(Protocol):
    def __call__(
        self,
        method: str,
        path: str,
        token: str | None,
        *,
        query: dict | None = None,
        body: dict | None = None,
    ) -> Awaitable[dict]: ...


ERROR_MESSAGES = {
    "invalid_request": "Server rejected the request parameters",
    "unauthorized": "Server rejected the credentials",
    "not_found": "Resource missing or inaccessible",
    "board_read_required": "Read the current board before acknowledging it",
    "board_ack_required": "Confirm the current board before exchanging messages",
    "conflict": "Request conflicts with existing server state",
    "invitation_token_retired": (
        "Member-bound invitation tokens are retired; create a room share instead"
    ),
    "membership_changed": "This session's room membership has changed",
    "member_retired": "This member's binding has been retired",
    "binding_changed": "The member binding changed before the request completed",
    "binding_pinned": "The Client owner must transfer this static binding",
    "wake_in_flight": "Another wake is outstanding for this member binding",
    "binding_in_use": "This member is already bound to another session; pass force=true to take over",
    "binding_displaced": "This session was displaced. Stay disconnected until your human explicitly asks in a new message",
    "binding_unbound": "This session has no active TeamUp member binding; call teamup_connect_binding or teamup_register",
    "binding_cooldown": "This member binding is in its 60-second cooldown after a remote takeover",
    "invalid_mention": "Mention must target another member of the room",
    "invalid_peer": "DM peer must be another available member of this team",
    "rate_limited": "Too many login attempts. Try again later",
}


def unavailable(failure=None, *, refusal=None):
    """``refusal`` says why no attempt can succeed with this profile (#858)."""
    error = ClientError("unavailable", refusal or "TeamUp Server is unavailable")
    # Why a direct origin could not be used (#572). Not part of the IPC envelope.
    error.failure = failure
    return error


def not_sent(refusal=None):
    return ClientError(
        "not_sent",
        f"The request was not sent. {refusal}" if refusal
        else "The request was not sent; retry with the same request ID",
    )


def outcome_unknown():
    return ClientError(
        "outcome_unknown",
        "The request outcome is unknown; reconcile by request ID before retrying",
    )


_SEND_PATH = re.compile(r"^/(?:rooms/[^/]+/messages|dms/[^/]+/messages|room-commands)$")


def _is_send(method, path):
    return method == "POST" and _SEND_PATH.fullmatch(path) is not None


# Explicit Server-defined 4xx codes that may reject a send without committing it.
_SERVER_SEND_REJECTIONS = frozenset({
    "binding_changed",
    "binding_cooldown",
    "binding_displaced",
    "binding_in_use",
    "binding_pinned",
    "binding_unbound",
    "board_ack_required",
    "board_read_required",
    "conflict",
    "forbidden",
    "invalid_mention",
    "invalid_peer",
    "invalid_request",
    "member_identity_changed",
    "member_retired",
    "membership_changed",
    "not_found",
    "private_transport_unavailable",
    "rate_limited",
    "room_archived",
    "room_has_live_children",
    "server_generation_changed",
    "session_expired",
    "session_revoked",
    "sync_reset_required",
    "unauthorized",
    "wake_in_flight",
})


def _send_status_error(response, *, member_auth):
    """Pass through only a defined 4xx Server rejection; anything else is unknown."""
    status = response.status_code
    if not 400 <= status < 500:
        return outcome_unknown()
    try:
        error = decode_json(response.content)["error"]
        code = error["code"]
    except (KeyError, TypeError, ValueError, RecursionError):
        return outcome_unknown()
    if not (isinstance(code, str) and code in _SERVER_SEND_REJECTIONS):
        return outcome_unknown()
    if member_auth and status == 401:
        if code in {"unauthorized", "session_expired", "session_revoked"}:
            return ClientError(
                "not_registered", "This binding has not registered with TeamUp"
            )
        return outcome_unknown()
    return ClientError(
        code,
        ERROR_MESSAGES.get(code, "Server rejected the request"),
        reason=refusal_reason(
            error.get("reason") if isinstance(error, dict) else None
        ),
    )


def _status_error(response, *, member_auth):
    if response.status_code >= 500 or response.status_code < 400:
        return unavailable(SERVER_UNAVAILABLE)
    if member_auth and response.status_code == 401:
        return ClientError(
            "not_registered", "This binding has not registered with TeamUp"
        )
    try:
        error = decode_json(response.content)["error"]
        code = error["code"]
        if isinstance(code, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,63}", code):
            refusal = ClientError(
                code,
                ERROR_MESSAGES.get(code, "Server rejected the request"),
                reason=refusal_reason(
                    error.get("reason") if isinstance(error, dict) else None
                ),
            )
            refusal.denied = response.status_code in (401, 403)
            return refusal
    except (KeyError, TypeError, ValueError, RecursionError):
        pass
    return unavailable(SERVER_UNAVAILABLE)


async def console_account_owner(request, token, *, include_session_status=False):
    query = {"include_owner": "true"}
    if include_session_status:
        query["include_session_status"] = "true"
    try:
        capabilities = await request(
            "GET", "/auth/capabilities", token, query=query, member_auth=False,
        )
    except ClientError as error:
        if error.code != "not_found":
            raise
        return None
    owner = capabilities.get("owner_id")
    if "owner_id" in capabilities and not is_string(owner, 256):
        raise unavailable()
    return owner


_WORKSPACE_RENEWAL_PATH = "/auth/session/renew"


def _required_renewal_error(response: httpx.Response) -> ClientError:
    """Classify proxy responses by status, never by arbitrary upstream text."""
    status = response.status_code
    if status in (408, 425) or status >= 500:
        return unavailable()
    if status == 429:
        return ClientError("rate_limited", ERROR_MESSAGES["rate_limited"])
    if status == 404:
        return ClientError("not_found", ERROR_MESSAGES["not_found"])
    if status == 401:
        error = _status_error(response, member_auth=False)
        if error.code in ("unauthorized", "session_expired", "session_revoked"):
            return error
    if status == 403:
        return ClientError("forbidden", "Server rejected renewal")
    # Redirects, rejected requests and unexpected endpoints are terminal.
    return ClientError("invalid_request", "Server rejected renewal")


class WorkspaceRenewal:
    """Renew a single active Workspace login over its existing upstream transport."""

    def __init__(self, upstream: "Upstream", token: str, secret: str, *, required: bool = False):
        self._required = required
        self._upstream = upstream
        self._token = token
        self._secret = secret
        self._lock = asyncio.Lock()
        self._next_check: float | None = None

    async def check(self) -> None:
        async with self._lock:
            if self._next_check is not None and monotonic() < self._next_check:
                return
            try:
                result = await self._upstream.request(
                    "POST", _WORKSPACE_RENEWAL_PATH, self._token,
                    body={"renewal_secret": self._secret}, member_auth=False,
                    **({"required_renewal": True} if self._required else {}),
                )
            except ClientError as exc:
                if self._required or exc.code != "not_found":
                    raise
                # A Server rollback can remove renewal while the account token is live.
            else:
                if set(result) != {"expires_at"} or not is_integer(result["expires_at"], 1):
                    raise unavailable()
            self._next_check = monotonic() + 60


REQUEST_POOL_COUNT = 8
# Also the number of idle connections each pool keeps. Once a pool holds more connections than
# it may keep, busy ones included, httpcore closes each one after its response, and a busy
# Windows Client runs out of local ports.
POOL_CONNECTIONS = 32
# How long a request waits without being offered a connection. It is not a total: httpcore
# starts the wait again when another request takes the connection first.
POOL_WAIT_SECONDS = 4
# How long after a response the Client may reuse its connection. A Server closes an idle
# connection after 5 s or more, and a request that meets that close fails without saying
# whether a write was applied. Client-Server v1 ("Idle connections") keeps this 3 s below
# the lowest Server limit, which is 5 s for as long as older Servers are in service.
# HTTPX's default is that same 5 s.
IDLE_REUSE_SECONDS = 2.0
SERVER_READ_SECONDS = 30 if sys.platform == "win32" else 10


class NoTurn(ClientError):
    """The request waited too long inside the Client. It says nothing about the Server."""

    def __init__(self):
        super().__init__("unavailable", "TeamUp Client is busy; try again")


async def _to_the_end(operation):
    """Finish a short operation even if the caller is cancelled, then let that take effect."""
    task = asyncio.ensure_future(operation)
    cancelled = None
    while not task.done():
        try:
            await asyncio.wait({task})
        except asyncio.CancelledError as error:
            cancelled = error
    if cancelled is not None:
        raise cancelled
    return task.result()


class _Network(httpcore.AnyIOBackend):
    """Remembers the one stream it opened for its connection."""

    stream: httpcore.AsyncNetworkStream | None = None

    async def connect_tcp(self, *args, **options):
        self.stream = await super().connect_tcp(*args, **options)
        return self.stream

    async def connect_unix_socket(self, *args, **options):
        self.stream = await super().connect_unix_socket(*args, **options)
        return self.stream


# httpcore reports this step to a request's trace after it has marked the connection as
# used and before it writes the first byte.
_WRITING = "http11.send_request_headers.started"


class _Connection(httpcore.AsyncHTTPConnection):
    """A connection that takes no request once it is to be closed (#845).

    httpcore gives a request its connection and starts to use it a few steps later. Until
    then the connection still looks idle, so another request can find it expired, or
    dropped by the Server, and decide to close it. That close would land before, during or
    after the writing of the first request. So a request looks once more right before it
    writes, and leaves a connection that is to be closed. The pool then gives it another.
    """

    def __init__(self, **options):
        self._network = _Network()
        self._to_close = False
        super().__init__(network_backend=self._network, **options)

    def has_expired(self):
        # The pool closes every connection for which this is true.
        self._to_close = self._to_close or super().has_expired()
        return self._to_close

    async def handle_async_request(self, request):
        if self.has_expired():
            raise httpcore.ConnectionNotAvailable()
        # Only a reused connection can be stale. A Server that drops every new one must
        # cause an error, not an endless search for another.
        reused = self._network.stream
        extensions = request.extensions
        outer = extensions.get("trace")

        async def trace(event, info):
            if event == _WRITING and (
                self._to_close or (reused is not None and reused.get_extra_info("is_readable"))
            ):
                raise httpcore.ConnectionNotAvailable()
            if outer is not None:
                await outer(event, info)

        request.extensions = {**extensions, "trace": trace}
        try:
            return await super().handle_async_request(request)
        except BaseException:
            # httpcore drops a socket whose TLS handshake is cancelled without closing it.
            if self.is_closed() and self._network.stream is not None:
                with anyio.CancelScope(shield=True):
                    await self._network.stream.aclose()
            raise
        finally:
            request.extensions = extensions


class _Pool(httpcore.AsyncConnectionPool):
    def __init__(self, *, ssl_context, limits, uds):
        self._connection_options = {
            "ssl_context": ssl_context, "keepalive_expiry": limits.keepalive_expiry, "uds": uds,
        }
        super().__init__(
            max_connections=limits.max_connections,
            max_keepalive_connections=limits.max_keepalive_connections,
            **self._connection_options,
        )

    def create_connection(self, origin):
        return _Connection(origin=origin, **self._connection_options)


@contextmanager
def _httpx_errors():
    try:
        yield
    except (
        httpcore.TimeoutException, httpcore.NetworkError, httpcore.ProtocolError,
        httpcore.ProxyError, httpcore.UnsupportedProtocol,
    ) as exc:
        # HTTPX names its transport errors after httpcore's.
        raise getattr(httpx, type(exc).__name__)(str(exc)) from exc


class _ResponseStream(httpx.AsyncByteStream):
    def __init__(self, stream):
        self._stream = stream

    async def __aiter__(self):
        with _httpx_errors():
            async for part in self._stream:
                yield part

    async def aclose(self):
        await self._stream.aclose()


class _Transport(httpx.AsyncBaseTransport):
    """HTTPX's own transport, except for the pool: HTTPX does not let a caller choose it."""

    def __init__(self, pool):
        self._pool = pool

    async def handle_async_request(self, request):
        url = request.url
        with _httpx_errors():
            response = await self._pool.handle_async_request(httpcore.Request(
                method=request.method,
                url=httpcore.URL(
                    scheme=url.raw_scheme, host=url.raw_host, port=url.port, target=url.raw_path,
                ),
                headers=request.headers.raw,
                content=request.stream,
                extensions=request.extensions,
            ))
        return httpx.Response(
            response.status, headers=response.headers, stream=_ResponseStream(response.stream),
            extensions=response.extensions,
        )

    async def aclose(self):
        await _to_the_end(self._pool.aclose())


@asynccontextmanager
async def connect(config, *, transport_ready=None):
    server_socket = None
    refusal = server_socket_refusal(config.server_socket, managed=config.managed_ssh is not None)
    if config.managed_ssh is not None:
        if transport_ready is None:
            raise unavailable(refusal=refusal)
        server_socket = config.server_socket
    elif config.server_socket is not None:
        try:
            server_socket = private_forward_socket(config.server_socket)
        except (OSError, LocalError, RuntimeError):
            raise unavailable(refusal=refusal) from None

    uds = None if server_socket is None else str(server_socket)
    # A forwarded socket keeps HTTPX's default trust.
    ssl_context = httpx.create_ssl_context(
        verify=config.tls if uds is None else True, trust_env=False,
    )

    def client(limits):
        return httpx.AsyncClient(
            base_url=config.server_url,
            timeout=httpx.Timeout(10, pool=POOL_WAIT_SECONDS),
            trust_env=False,
            follow_redirects=False,
            transport=_Transport(_Pool(ssl_context=ssl_context, limits=limits, uds=uds)),
        )

    # Use smaller pools so each request scans fewer connections.
    request_limits = httpx.Limits(
        max_connections=POOL_CONNECTIONS,
        max_keepalive_connections=POOL_CONNECTIONS,
        keepalive_expiry=IDLE_REUSE_SECONDS,
    )
    stream_limits = httpx.Limits(max_connections=None, max_keepalive_connections=0)
    async with AsyncExitStack() as stack:
        request_clients = [
            await stack.enter_async_context(client(request_limits))
            for _ in range(REQUEST_POOL_COUNT)
        ]
        streams = await stack.enter_async_context(client(stream_limits))
        upstream = Upstream(
            request_clients, streams, server_socket=server_socket, transport_ready=transport_ready,
            refusal=refusal,
        )
        # Last in, so it runs before the pools close.
        stack.push_async_callback(upstream.end_requests)
        yield upstream


class _Ended(Exception):
    """The Client closed its connections while this request was running."""


class Upstream:
    def __init__(self, request_clients, streams, *, server_socket=None, transport_ready=None, refusal=None):
        self._refusal = refusal
        self._request_clients = request_clients
        self._streams = streams
        self.server_socket = server_socket
        self._transport_ready = transport_ready
        self._closed = False
        self._running: set[anyio.CancelScope] = set()
        self._all_ended = asyncio.Event()

    async def end_requests(self):
        """End every running request and refuse new ones, so that the pools can close.

        A pool only closes the connections it has. A request that is still connecting
        would finish afterwards and leave its socket open (#846).
        """
        self._closed = True
        for scope in self._running:
            scope.cancel()
        if self._running:
            await _to_the_end(self._all_ended.wait())

    async def _exchange(self, operation):
        with anyio.CancelScope() as scope:
            self._running.add(scope)
            try:
                return await operation
            finally:
                self._running.discard(scope)
                if self._closed and not self._running:
                    self._all_ended.set()
        raise _Ended

    def _require_transport(self, *, send=False):
        if self._closed or self._refusal is not None or (
            self._transport_ready is not None and not self._transport_ready()
        ):
            if send:
                raise not_sent(self._refusal)
            raise unavailable(refusal=self._refusal)

    async def login_workspace(self, username: str, password: str, *, required: bool = False) -> tuple[str, str | None]:
        secret = token_urlsafe(32)
        try:
            token = await self.login(username, password, renewal_secret=secret)
        except ClientError as exc:
            if required or exc.code != "invalid_request":
                raise
            # Older Servers reject unknown fields before checking the password.
            return await self.login(username, password), None
        return token, secret

    async def login(self, username, password, *, renewal_secret: str | None = None):
        body = {"username": username, "password": password}
        if renewal_secret is not None:
            body["renewal_secret"] = renewal_secret
        try:
            result = await self.request(
                "POST",
                "/auth/login",
                body=body,
                member_auth=False,
            )
        except ClientError as exc:
            if exc.code in {
                "unauthorized",
                "invalid_request",
                "rate_limited",
                "unavailable",
            }:
                raise
            if exc.code in {"session_expired", "session_revoked"}:
                # Sign-in names no session, so this says nothing about a saved
                # one and must not end it. The Server did answer: no class, and an
                # earlier one is over.
                error = unavailable()
                error.answered = True
                raise error from None
            if getattr(exc, "denied", False):
                raise  # A refusal this Client does not know is still TeamUp's own.
            raise unavailable(SERVER_UNAVAILABLE) from None
        if (
            set(result) != {"access_token", "expires_at"}
            or not is_secret(result["access_token"])
            or not is_integer(result["expires_at"], 1)
        ):
            raise unavailable(SERVER_UNAVAILABLE)
        return result["access_token"]

    async def request(
        self, method, path, token=None, *, query=None, body=None, member_auth=True,
        required_renewal: bool = False,
    ):
        send = _is_send(method, path)
        self._require_transport(send=send)
        headers = {"Accept": "application/json"}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        client = self._request_clients[hash(token) % len(self._request_clients)]
        options: dict[str, Any] = (
            {"timeout": httpx.Timeout(10, read=SERVER_READ_SECONDS, pool=POOL_WAIT_SECONDS)}
            if method == "GET" and SERVER_READ_SECONDS != 10 else {}
        )
        if required_renewal:
            options["follow_redirects"] = False
        writing = False
        if send:
            async def trace(event, _info):
                nonlocal writing
                writing = writing or event == _WRITING

            options["extensions"] = {"trace": trace}
        for attempt in range(2):
            self._require_transport(send=send)
            exchange_step.set("waiting")
            try:
                response = await self._exchange(client.request(
                    method, f"/v1{path}", headers=headers, params=query, json=body,
                    **options,
                ))
                exchange_step.set("answered")
                break
            except _Ended:
                if send:
                    raise (outcome_unknown() if writing else not_sent()) from None
                raise unavailable() from None
            except (httpx.RemoteProtocolError, httpx.ReadError, httpx.WriteError, httpx.ConnectError) as exc:
                if send:
                    raise (not_sent() if isinstance(exc, httpx.ConnectError)
                           else outcome_unknown()) from None
                if method != "GET" or attempt:
                    raise unavailable(transport_failure(exc)) from None
            except httpx.PoolTimeout:
                raise (not_sent() if send else NoTurn()) from None
            except httpx.ConnectTimeout as exc:
                raise (not_sent() if send else unavailable(transport_failure(exc))) from None
            except httpx.HTTPError as exc:
                raise (outcome_unknown() if send else unavailable(transport_failure(exc))) from None
            except RuntimeError:
                if not client.is_closed:
                    raise
                raise (outcome_unknown() if send else unavailable()) from None
        if required_renewal and response.status_code >= 300:
            raise _required_renewal_error(response)
        if response.status_code == 404:
            if method == "GET" and path == "/version":
                return {}  # Older Servers have no build metadata endpoint.
            if method == "POST" and path == _WORKSPACE_RENEWAL_PATH:
                raise ClientError("not_found", ERROR_MESSAGES["not_found"])
        if response.status_code != 200:
            if send:
                raise _send_status_error(response, member_auth=member_auth)
            raise _status_error(response, member_auth=member_auth)
        try:
            result = decode_json(response.content)
        except (ValueError, RecursionError):
            raise (outcome_unknown() if send else unavailable(SERVER_UNAVAILABLE)) from None
        if not isinstance(result, dict) or (send and not result):
            raise (outcome_unknown() if send else unavailable(SERVER_UNAVAILABLE))
        return result

    @asynccontextmanager
    async def events(self, token):
        self._require_transport()
        try:
            # An open stream ends when its pool closes; only the opening needs ending.
            response = await self._exchange(self._streams.send(
                self._streams.build_request(
                    "GET",
                    "/v1/events",
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Accept": "text/event-stream",
                    },
                    timeout=httpx.Timeout(10, read=45),
                ),
                stream=True,
            ))
            try:
                if response.status_code != 200:
                    # The worker can retry all stream failures without accessing an error body.
                    raise unavailable()
                if (
                    response.headers.get("content-type", "").split(";", 1)[0]
                    != "text/event-stream"
                ):
                    raise unavailable()
                yield response.aiter_lines()
            finally:
                await response.aclose()
        except (httpx.HTTPError, _Ended):
            raise unavailable() from None
