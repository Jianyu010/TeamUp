"""Helpers for the Server subprocess the Server tests start.

Kept out of ``test_contract`` so the tests that exercise these pieces do not
import a test module.
"""

import sys
from collections import deque
from time import monotonic, sleep

import httpx
import pytest

# Starting the Server subprocess is dominated by imports (about 1.9 s on
# Windows) and database setup: measured cold starts on Windows took 2.1 s to
# 3.8 s, so a 5 s readiness limit left almost no headroom on a loaded runner.
# No product contract sets a startup budget, so waiting for the Server to
# answer has its own bounded budget, and a Server that never answers still
# fails the test.
SERVER_STARTUP_TIMEOUT = 30.0
# One request keeps httpx's default budget, so a request that stalls partway
# through a run still fails instead of waiting for the startup wait.
SERVER_REQUEST_TIMEOUT = 5.0

# Large enough for a whole faulthandler dump from the stall watcher.
_STDERR_TAIL_BYTES = 65536


def _stderr_tail(path):
    """The end of the Server's stderr file, or a note that it is unavailable."""
    try:
        with open(path, "rb") as handle:
            handle.seek(0, 2)
            size = handle.tell()
            handle.seek(max(0, size - _STDERR_TAIL_BYTES))
            return handle.read().decode("utf-8", "replace")
    except OSError:
        return "(unavailable)"


def server_stderr(process):
    """The Server's stderr text, which ``live_server`` writes beside its database."""
    try:
        with open(process.stderr_log, "r", encoding="utf-8", errors="replace") as handle:
            return handle.read()
    except OSError:
        return "(unavailable)"


class _TailClient(httpx.Client):
    """A test client that attaches the Server's stderr tail to a read timeout."""

    def __init__(self, *args, stderr_path, **kwargs):
        super().__init__(*args, **kwargs)
        self._stderr_path = stderr_path

    def request(self, *args, **kwargs):
        try:
            return super().request(*args, **kwargs)
        except httpx.ReadTimeout as error:
            note = f"Server stderr tail:\n{_stderr_tail(self._stderr_path) or '(empty)'}"
            error.add_note(note)
            print(note, file=sys.stderr)
            raise


_REQUEST_HISTORY = 20
_WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def _stall_report(method, url, duration, history, process, stderr_path):
    """Describe a request that timed out, for the failing test's output."""
    path = "write (takes the in-process write lock)" if method in _WRITE_METHODS else "read"
    state = "running" if process.poll() is None else f"exited {process.poll()}"
    lines = [
        f"Stalled request: {method} {url} after {duration:.2f}s",
        f"Request path: {path}",
        f"Server process: {state}",
        "Recent requests (method, path, seconds):",
    ]
    lines.extend(
        f"  {entry[0]} {entry[1]} {entry[2]:.2f}" for entry in list(history)[-10:]
    )
    lines.append("Server stderr tail:")
    lines.append(_stderr_tail(stderr_path) or "(empty)")
    return "\n".join(lines)


class _TimedClient(_TailClient):
    """A test client that times every request and reports a read timeout."""

    def __init__(self, *args, process, dump_trigger=None, **kwargs):
        super().__init__(*args, **kwargs)
        self._process = process
        self._dump_trigger = dump_trigger
        self._history = deque(maxlen=_REQUEST_HISTORY)

    def _request_dump(self):
        """Ask the Server child for a stack dump, then give it a moment."""
        if self._dump_trigger is None:
            return
        try:
            with open(self._dump_trigger, "w", encoding="utf-8"):
                pass
        except OSError:
            return
        sleep(1.0)

    def request(self, *args, **kwargs):
        method = args[0] if args else kwargs.get("method", "")
        url = args[1] if len(args) > 1 else kwargs.get("url", "")
        started = monotonic()
        try:
            response = super().request(*args, **kwargs)
        except httpx.ReadTimeout as error:
            duration = monotonic() - started
            self._history.append((method, str(url), duration))
            self._request_dump()
            report = _stall_report(
                method, str(url), duration, self._history, self._process, self._stderr_path
            )
            error.add_note(report)
            print(report, file=sys.stderr)
            raise
        self._history.append((method, str(url), monotonic() - started))
        return response


def _await_ready(client, process, timeout):
    """Poll the Server until it answers unauthenticated, or fail the test."""
    deadline = monotonic() + timeout
    last_error = None
    while monotonic() < deadline and process.poll() is None:
        try:
            response = client.get("/v1/members/me")
        except httpx.TransportError as error:
            # Not listening yet, or still starting once the socket is bound.
            last_error = type(error).__name__
            sleep(0.02)
            continue
        assert response.status_code == 401
        return
    if process.poll() is not None:
        pytest.fail(f"Server exited on startup: {server_stderr(process)}")
    pytest.fail(
        f"Server did not start within {timeout:g} seconds "
        f"(last probe error: {last_error or 'none'})\n"
        f"Server stderr tail:\n{_stderr_tail(process.stderr_log)}"
    )
