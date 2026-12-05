"""DeepSeek Harness Desktop loopback wake adapter."""

import ctypes
import json
import os
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit

import httpx

DSH_TIMEOUT = 15
DSH_STATE = Path.home() / ".dsh/teamup-wake.state.json"
DSH_SESSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")


def default_dsh_state(environ=None):
    env = os.environ if environ is None else environ
    dsh_home = env.get("DSH_HOME")
    candidate = Path(dsh_home) / "teamup-wake.state.json" if dsh_home else DSH_STATE
    return str(candidate) if candidate.is_file() else ""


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


def _dsh_endpoint(state_path):
    path = Path(state_path)
    if path.stat().st_size > 1_000_000:
        raise ValueError("Oversized DSH wake state")
    data = json.loads(path.read_text(encoding="utf-8"))
    url_raw = data["url"]
    token = data["token"]
    port = data["port"]
    pid = data["pid"]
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
    return url.geturl(), token


async def submit_dsh(state_path, address, token, text):
    """Queue one user message into a live DeepSeek Harness Desktop session.

    Returns True when the DSH Desktop wake plugin accepted it, False on a
    definitive error, and None when the outcome is unknown after sending.
    """
    if not state_path or DSH_SESSION.fullmatch(address) is None:
        return False
    try:
        url, bearer = _dsh_endpoint(state_path)
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
        return False
    try:
        async with httpx.AsyncClient(trust_env=False, timeout=DSH_TIMEOUT) as client:
            response = await client.post(
                url,
                headers={"Authorization": f"Bearer {bearer}"},
                json={"sessionId": address, "text": text},
            )
    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
        return False
    except (httpx.TimeoutException, httpx.HTTPError):
        return None
    if response.status_code != 200:
        return False
    try:
        payload = response.json()
    except ValueError:
        return False
    return (
        isinstance(payload, dict)
        and payload.get("ok") is True
        and payload.get("sessionId") == address
    )
