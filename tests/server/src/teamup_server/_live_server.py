"""Helpers for the Server subprocess the Server tests start.

Kept out of ``test_contract`` so the tests that exercise these pieces do not
import a test module.
"""

import sys
from contextlib import contextmanager
from time import monotonic, sleep

import httpx
import pytest

from tests._env import PROCESS_START_TIMEOUT

# Starting the Server subprocess is dominated by imports (about 1.9 s on
# Windows) and database setup: measured cold starts on Windows took 2.1 s to
# 3.8 s, so a 5 s readiness limit left almost no headroom on a loaded runner.
# No product contract sets a startup budget, so waiting for the Server to
# answer has its own bounded budget, shared by every test that waits for a
# process to start, and a Server that never answers still fails the test.
SERVER_STARTUP_TIMEOUT = PROCESS_START_TIMEOUT
# One request keeps httpx's default budget, so a request that stalls partway
# through a run still fails instead of waiting for the startup wait.
SERVER_REQUEST_TIMEOUT = 5.0

_STDERR_TAIL_BYTES = 4000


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

    def send(self, *args, **kwargs):
        # Every request goes through here, including the ones ``stream`` opens.
        with self._reporting():
            return super().send(*args, **kwargs)

    @contextmanager
    def stream(self, *args, **kwargs):
        # The body is read after ``send`` returns, inside the caller's block.
        with self._reporting(), super().stream(*args, **kwargs) as response:
            yield response

    @contextmanager
    def _reporting(self):
        try:
            yield
        except httpx.ReadTimeout as error:
            if not getattr(error, "__notes__", None):
                note = f"Server stderr tail:\n{_stderr_tail(self._stderr_path) or '(empty)'}"
                error.add_note(note)
                print(note, file=sys.stderr)
            raise


def _await_ready(client, process, timeout):
    """Poll the Server until it answers unauthenticated, or fail the test."""
    deadline = monotonic() + timeout
    last_error = None
    while monotonic() < deadline and process.poll() is None:
        try:
            # The last probe gets only the time that is left of the startup budget.
            left = max(deadline - monotonic(), 0.1)
            response = client.get(
                "/v1/members/me", timeout=min(SERVER_REQUEST_TIMEOUT, left)
            )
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
