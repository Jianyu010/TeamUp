"""DeepSeek Harness Desktop loopback wake adapter."""

import ctypes
import json
import os
import re
import ssl
import sys
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx
from teamup_client.wake_driver import WakeDriver, WakeObservation, wake_input_digest

DSH_TIMEOUT = 15
# _dsh_endpoint accepts only loopback HTTP. This context trusts no certificate and is
# shared, because HTTPX would otherwise load its trusted certificates for every request.
_NO_TRUST = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
# None when the process has no home directory: it has no default state file, so the
# DSH Driver then needs `DSH_HOME` or an explicit `dsh_state`.
DSH_STATE: Path | None
try:
    DSH_STATE = Path.home() / ".dsh/teamup-wake.state.json"
except RuntimeError:
    DSH_STATE = None
DSH_SESSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
TRACKED_QUEUE = "tracked-queue-v1"
_ITEM_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_OBSERVED = {"queued", "in_progress", "completed", "failed_turn"}
_QUEUE_RECEIPTS = {
    "submit": {"accepted", "failed"},
    "edit": {"updated", "blocked"},
    "observe": _OBSERVED,
    "retract": _OBSERVED | {"retracted"},
}
_QUEUE_REJECTIONS = {
    (400, "invalid_session_id"): "failed",
    (400, "invalid_queue_request"): "failed",
    (400, "invalid_text"): "failed",
    (400, "Invalid JSON payload"): "failed",
    (401, "unauthorized"): "failed",
    (404, "not_found"): "unsupported",
    (405, "method_not_allowed"): "failed",
    (413, "Request body too large"): "failed",
}


@dataclass(frozen=True)
class _DshEndpoint:
    url: str
    token: str = field(repr=False)
    tracked: bool
    pid: int

    @property
    def identity(self) -> tuple[int, str, str]:
        """The app this endpoint names: its process, address and token."""
        return (self.pid, self.url, self.token)


def default_dsh_state(environ=None):
    env = os.environ if environ is None else environ
    dsh_home = env.get("DSH_HOME")
    candidate = Path(dsh_home) / "teamup-wake.state.json" if dsh_home else DSH_STATE
    return str(candidate) if candidate is not None and candidate.is_file() else ""


def _pid_alive(pid):
    """True when process `pid` is currently running."""
    if pid <= 0 or pid > 2**31 - 1:
        return False
    if sys.platform == "win32":
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
        kernel32.GetExitCodeProcess.restype = ctypes.c_int
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_int
        handle = kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            return ctypes.get_last_error() == 5  # ERROR_ACCESS_DENIED -> alive
        try:
            exit_code = ctypes.c_uint32()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            return exit_code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except (OSError, OverflowError):
        return False
    return True


def _dsh_endpoint(state_path: str) -> _DshEndpoint:
    path = Path(state_path)
    if path.stat().st_size > 1_000_000:
        raise ValueError("Oversized DSH wake state")
    data = json.loads(path.read_text(encoding="utf-8"))
    url_raw = data["url"]
    token = data["token"]
    port = data["port"]
    pid = data["pid"]
    if not isinstance(url_raw, str):
        raise TypeError("DSH wake endpoint URL must be a string")
    url = urlsplit(url_raw)
    if not (
        data.get("version") == 1
        and data.get("lifecycleStatus") == "running"
        and isinstance(token, str) and len(token) >= 32
        and url.scheme == "http"
        and url.hostname in {"127.0.0.1", "localhost", "::1"}
        and url.path == "/wake"
        and not url.query and not url.fragment
        and url.username is None and url.password is None
        and type(port) is int and 1 <= port <= 65535
        and url.port == port
        and type(pid) is int and 0 < pid <= 2**31 - 1
    ):
        raise ValueError("Invalid DSH wake endpoint")
    if not _pid_alive(pid):
        raise ValueError("DSH wake process is not running")
    capabilities = data.get("capabilities")
    tracked = isinstance(capabilities, list) and TRACKED_QUEUE in capabilities
    return _DshEndpoint(url.geturl(), token, tracked, pid)


class _Refusals:
    """What the app refused for a chat, with the app that refused it. In memory only."""

    def __init__(self) -> None:
        self._by_chat: dict[str, tuple[int, str, str]] = {}

    def remember(self, address: str, endpoint: _DshEndpoint) -> None:
        self._by_chat[address] = endpoint.identity

    def forget(self, address: str) -> None:
        self._by_chat.pop(address, None)

    def stands(self, address: str, endpoint: _DshEndpoint) -> bool:
        """Whether the app that refused this chat is still the one the state file names."""
        return self._by_chat.get(address) == endpoint.identity


def _unusable_reason(
    state_path: str, refusals: _Refusals, address: str, *, require_tracked: bool = False,
) -> str | None:
    """Why a wake to `address` cannot be submitted now. Reads the state file, never the network."""
    try:
        endpoint = _dsh_endpoint(state_path)
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return "state"
    if require_tracked and not endpoint.tracked:
        return "state"
    return "app" if refusals.stands(address, endpoint) else None


class _BlockedSubmission(Exception):
    pass


class _GuardedBody(httpx.AsyncByteStream):
    def __init__(self, content: bytes, permitted: Callable[[], bool]):
        self._content = content
        self._permitted = permitted

    async def __aiter__(self) -> AsyncIterator[bytes]:
        # HTTPX consumes the body after connecting. A denied request can have
        # sent headers, but never sends the DM or other request data.
        if not self._permitted():
            raise _BlockedSubmission
        yield self._content


async def _post(client, url, token, body, permitted):
    request = client.build_request(
        "POST", url, headers={"Authorization": f"Bearer {token}"}, json=body,
    )
    if permitted is not None:
        request.stream = _GuardedBody(request.read(), permitted)
    return await client.send(request)


async def submit_dsh(state_path, address, token, text, *, permitted=None, refusals=None):
    """Queue one user message into a live DeepSeek Harness Desktop session.

    Returns True when the DSH Desktop wake plugin accepted it, False on a
    definitive error, and None when the outcome is unknown after sending.
    ``refusals`` remembers the app's refusals for the status, which never asks
    the app itself.
    """
    if not state_path or DSH_SESSION.fullmatch(address) is None:
        return False
    try:
        endpoint = _dsh_endpoint(state_path)
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
        return False
    try:
        async with httpx.AsyncClient(verify=_NO_TRUST, trust_env=False, timeout=DSH_TIMEOUT) as client:
            response = await _post(
                client, endpoint.url, endpoint.token,
                {"sessionId": address, "text": text}, permitted,
            )
    except (httpx.ConnectError, httpx.ConnectTimeout):
        # Nothing answers at the address the state file names.
        if refusals is not None:
            refusals.remember(address, endpoint)
        return False
    except (_BlockedSubmission, httpx.PoolTimeout):
        return False
    except (httpx.TimeoutException, httpx.HTTPError):
        return None
    if response.status_code != 200:
        if refusals is not None and response.status_code == 404:
            # The app answers, but it does not have this chat open.
            refusals.remember(address, endpoint)
        return False
    try:
        payload = response.json()
    except ValueError:
        return False
    accepted = (
        isinstance(payload, dict)
        and payload.get("ok") is True
        and payload.get("sessionId") == address
    )
    if accepted and refusals is not None:
        refusals.forget(address)
    return accepted


class DshDriver:
    """Submit through `POST /wake` for one selected state file."""

    def __init__(self, state_path: str):
        self._state_path = state_path
        self._refusals = _Refusals()

    async def __call__(
        self, address: str, token: str | None, text: str, *,
        permitted: Callable[[], bool] | None = None,
    ) -> bool | None:
        return await submit_dsh(
            self._state_path, address, token, text,
            permitted=permitted, refusals=self._refusals,
        )

    def unusable_reason(self, address: str) -> str | None:
        return _unusable_reason(self._state_path, self._refusals, address)

    def forget_refusal(self, address: str) -> None:
        self._refusals.forget(address)


class DshQueueDriver:
    """Submit and observe one exact TeamUp occurrence in a DSH Desktop queue."""

    delivery_mode = "queue"
    batch_tracking_available = True
    batch_updates_available = True

    def __init__(self, state_path: str):
        self._state_path = state_path
        self._refusals = _Refusals()

    def unusable_reason(self, address: str) -> str | None:
        return _unusable_reason(self._state_path, self._refusals, address, require_tracked=True)

    def forget_refusal(self, address: str) -> None:
        self._refusals.forget(address)

    async def __call__(
        self, address: str, token: str | None, text: str, *,
        permitted: Callable[[], bool] | None = None,
    ) -> bool | None:
        return await submit_dsh(
            self._state_path, address, token, text,
            permitted=permitted, refusals=self._refusals,
        )

    async def _queue_exchange(
        self, address: str, marker: str, action: str, *,
        item_id: str | None = None, text: str | None = None,
        permitted: Callable[[], bool] | None = None,
    ) -> WakeObservation | dict[str, Any]:
        if DSH_SESSION.fullmatch(address) is None or (
            item_id is not None and (not isinstance(item_id, str) or not _ITEM_ID.fullmatch(item_id))
        ):
            return WakeObservation("failed")
        try:
            endpoint = _dsh_endpoint(self._state_path)
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            return WakeObservation("busy")
        if not endpoint.tracked:
            return WakeObservation("unsupported")

        request_id = f"teamup-wake-{wake_input_digest(marker)}"
        body = {"action": action, "sessionId": address, "requestId": request_id}
        if item_id is not None:
            body["itemId"] = item_id
        if text is not None:
            body["text"] = text
        try:
            async with httpx.AsyncClient(verify=_NO_TRUST, trust_env=False, timeout=DSH_TIMEOUT) as client:
                response = await _post(
                    client, endpoint.url + "/queue", endpoint.token, body, permitted,
                )
        except (httpx.ConnectError, httpx.ConnectTimeout):
            # Nothing answers at the address the state file names.
            self._refusals.remember(address, endpoint)
            return WakeObservation("busy")
        except (_BlockedSubmission, httpx.PoolTimeout):
            return WakeObservation("busy")
        except httpx.HTTPError:
            return WakeObservation("unknown")
        try:
            receipt = response.json()
        except (ValueError, RecursionError):
            return WakeObservation("unknown")
        if not isinstance(receipt, dict):
            return WakeObservation("unknown")
        if response.status_code != 200:
            error = receipt.get("error")
            if receipt.keys() == {"ok", "error"} and receipt["ok"] is False and isinstance(error, str):
                if (response.status_code, error) == (404, "not_found"):
                    # The app answers, but it does not have this chat open.
                    self._refusals.remember(address, endpoint)
                return WakeObservation(_QUEUE_REJECTIONS.get((response.status_code, error), "unknown"))
            return WakeObservation("unknown")
        if (
            receipt.get("sessionId") != address
            or receipt.get("requestId") != request_id
            or not isinstance(receipt.get("status"), str)
        ):
            return WakeObservation("unknown")
        self._refusals.forget(address)

        self._refusals.forget(address)
        return receipt

    async def _queue_request(
        self, address: str, marker: str, action: str, *,
        item_id: str | None = None, text: str | None = None,
        permitted: Callable[[], bool] | None = None,
    ) -> WakeObservation:
        receipt = await self._queue_exchange(
            address, marker, action, item_id=item_id, text=text, permitted=permitted,
        )
        if isinstance(receipt, WakeObservation):
            return receipt
        status = receipt["status"]
        if status not in _QUEUE_RECEIPTS[action]:
            return WakeObservation("unknown")
        native_id = receipt.get("itemId")
        digest = receipt.get("digest")
        if native_id is not None and (
            not isinstance(native_id, str) or not _ITEM_ID.fullmatch(native_id)
            or (item_id is not None and native_id != item_id)
        ):
            return WakeObservation("unknown")
        if digest is not None and (not isinstance(digest, str) or not _DIGEST.fullmatch(digest)):
            return WakeObservation("unknown")
        return WakeObservation(status, digest, native_id)

    async def _submit(
        self, address: str, marker: str, text: str, *, permitted: Callable[[], bool] | None = None,
    ) -> dict[str, str | None]:
        result = await self._queue_request(address, marker, "submit", text=text, permitted=permitted)
        if result.status == "accepted" and result.digest in (None, wake_input_digest(text)):
            return {"status": "in_flight", "submission_id": result.submission_id}
        if result.status in ("busy", "failed", "unsupported"):
            return {"status": result.status}
        return {"status": "unknown"}

    async def submit_tracked(
        self, address: str, marker: str, text: str, *,
        permitted: Callable[[], bool] | None = None,
        fallback_text: str | None = None,
        begin_fallback_write: Callable[[], bool] | None = None,
    ) -> dict[str, str | None]:
        result = await self._submit(address, marker, text, permitted=permitted)
        return {"status": "busy"} if result["status"] == "unsupported" else result

    async def submit_batch(
        self, address: str, marker: str, text: str, *, permitted: Callable[[], bool],
    ) -> dict[str, str | None]:
        return await self._submit(address, marker, text, permitted=permitted)

    async def update_batch(
        self, address: str, marker: str, submission_id: str, text: str, *,
        permitted: Callable[[], bool],
    ) -> str:
        if not submission_id:
            return "blocked"
        result = await self._queue_request(
            address, marker, "edit", item_id=submission_id, text=text, permitted=permitted,
        )
        if result.status in ("busy", "blocked", "failed"):
            return "blocked"
        if result.status == "unsupported":
            return "unsupported"
        if (
            result.status == "updated"
            and result.submission_id == submission_id
            and result.digest == wake_input_digest(text)
        ):
            return "updated"
        return "unknown"

    async def _inspect(self, address: str, marker: str) -> tuple[str, str]:
        receipt = await self._queue_exchange(address, marker, "inspect")
        if isinstance(receipt, dict) and receipt["status"] == "inspected":
            queue, turn = receipt.get("queue"), receipt.get("turn")
            if queue in ("empty", "pending", "unknown") and turn in ("idle", "active", "unknown"):
                return queue, turn
        return "unknown", "unknown"

    async def inspect_queue(self, address: str) -> Literal["empty", "pending", "unknown"]:
        queue, _ = await self._inspect(address, "queue-inspection")
        if queue == "empty":
            return "empty"
        return "pending" if queue == "pending" else "unknown"

    async def inspect_turn(
        self, address: str, marker: str, submission_id: str | None,
    ) -> Literal["active", "not_found", "unknown"]:
        # Owner release only. Recheck the queue in the same sample as the turn.
        # An idle session establishes no active turn, never a particular input's end.
        queue, turn = await self._inspect(address, marker)
        if turn == "active":
            return "active"
        return "not_found" if queue == "empty" and turn == "idle" else "unknown"

    async def inspect_batch(
        self, address: str, marker: str, submission_id: str | None, *, retract: bool = False,
    ) -> WakeObservation:
        result = await self._queue_request(
            address, marker, "retract" if retract else "observe", item_id=submission_id,
        )
        return result if result.submission_id and result.digest else WakeObservation("unknown")

    async def inspect_in_flight(
        self, address: str, marker: str, submission_id: str | None, *,
        retract: bool = False, control_digest: str | None = None,
    ) -> str:
        if retract and control_digest is not None:
            # Verify the stored control text before authorizing queue removal.
            observed = await self.inspect_batch(address, marker, submission_id)
            if observed.digest != control_digest:
                return "unknown"
            if observed.status != "queued":
                return observed.status
            submission_id = observed.submission_id
        observed = await self.inspect_batch(address, marker, submission_id, retract=retract)
        if control_digest is not None and observed.digest != control_digest:
            return "unknown"
        return observed.status


def dsh_driver(state_path: str) -> WakeDriver | None:
    if not state_path:
        return None
    try:
        endpoint = _dsh_endpoint(state_path)
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return None
    return DshQueueDriver(state_path) if endpoint.tracked else DshDriver(state_path)
