"""Helpers for the Server subprocess the Server tests start.

Kept out of ``test_contract`` so the tests that exercise these pieces do not
import a test module.
"""

import importlib.util
import os
import sys
import threading
from collections import deque
from contextlib import contextmanager
from pathlib import Path
from time import monotonic, sleep

import httpx
import pytest

from tests._env import PROCESS_START_TIMEOUT
from tests._source import ROOT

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

# The test-only stall watcher for a child process; see _stall_watch/sitecustomize.py.
STALL_DUMP_FLAG = "TEAMUP_TEST_SERVER_STALL_DUMP"
STALL_TRIGGER_ENV = "TEAMUP_TEST_SERVER_STALL_TRIGGER"
# Every dump is also appended to this file, if set, with the test that asked for it.
STALL_LOG_ENV = "TEAMUP_TEST_STALL_DUMP_LOG"
STALL_WATCH = Path(__file__).resolve().parents[2] / "_stall_watch"
# How long a failing test waits for the child to write its stacks. It runs only
# after a request has already timed out, so it changes no test budget.
_DUMP_WAIT_SECONDS = 5.0
_REQUEST_HISTORY = 10


def stall_dump_armed():
    return os.environ.get(STALL_DUMP_FLAG) == "1"


def stall_watch_env(env, trigger):
    """``env`` for a child that dumps its stacks when ``trigger`` appears."""
    path = env.get("PYTHONPATH")
    kept = os.environ.get(STALL_LOG_ENV)
    return env | {
        "PYTHONPATH": os.pathsep.join(filter(None, (path, str(STALL_WATCH)))),
        STALL_DUMP_FLAG: "1",
        STALL_TRIGGER_ENV: str(trigger),
    } | ({STALL_LOG_ENV: kept} if kept else {})


_STALL_LOG_MODULE = None


def _stall_log():
    """The lock both sides use for the shared stall log, loaded by path."""
    global _STALL_LOG_MODULE
    if _STALL_LOG_MODULE is None:
        spec = importlib.util.spec_from_file_location(
            "teamup_test_stall_log_turn", STALL_WATCH / "log_turn.py"
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _STALL_LOG_MODULE = module
    return _STALL_LOG_MODULE


def append_stall_log(kept, text):
    """Append a block to the shared stall log under the lock the children use."""
    try:
        _stall_log().append(kept, text)
    except (OSError, ImportError, AttributeError, SyntaxError) as error:
        print(
            f"stall-watch: shared log skipped ({type(error).__name__})",
            file=sys.stderr,
        )


def request_stack_dump(trigger):
    """Ask the child for its stacks and return them, or say why there are none."""
    trigger, output = Path(trigger), Path(f"{trigger}.out")
    if kept := os.environ.get(STALL_LOG_ENV):
        append_stall_log(kept, f"=== {os.environ.get('PYTEST_CURRENT_TEST')}\n")
    try:
        output.unlink(missing_ok=True)
        trigger.touch()
    except OSError as error:
        return f"(could not ask for a stack dump: {type(error).__name__})"
    deadline = monotonic() + _DUMP_WAIT_SECONDS
    # The watcher removes the trigger once the dump is complete.
    while trigger.exists():
        if monotonic() >= deadline:
            return (
                f"(no stack dump within {_DUMP_WAIT_SECONDS:g} seconds: the child "
                "has exited, is paused, or holds the interpreter lock)"
            )
        sleep(0.02)
    try:
        text = output.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return "(stack dump unavailable)"
    return text.replace(str(ROOT), "<repo>")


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
                note = self._report(error)
                error.add_note(note)
                print(note, file=sys.stderr)
            raise

    def _report(self, error):
        return f"Server stderr tail:\n{_stderr_tail(self._stderr_path) or '(empty)'}"


def _described(request):
    """Method and path only: a query string or body can carry message text."""
    return f"{request.method} {request.url.path}"


class _TimedClient(_TailClient):
    """Once ``watch`` is called, a read timeout also reports the Server's stacks."""

    _process = None

    def watch(self, process, dump_trigger):
        self._dump_trigger = dump_trigger
        self._history = deque(maxlen=_REQUEST_HISTORY)
        # A test may use one client from several threads. Reports take turns, because
        # they share one trigger file, and never hold up a request that succeeds.
        self._history_lock = threading.Lock()
        self._dump_lock = threading.Lock()
        # Last: requests and reports use the rest as soon as this is set.
        self._process = process

    def send(self, request, *args, **kwargs):
        if self._process is None:
            return super().send(request, *args, **kwargs)
        started = request.extensions["teamup_test_started"] = monotonic()
        response = super().send(request, *args, **kwargs)
        with self._history_lock:
            self._history.append((_described(request), monotonic() - started))
        return response

    def _report(self, error):
        if self._process is None:
            return super()._report(error)
        request = error.request
        started = request.extensions.get("teamup_test_started")
        waited = "an unknown time" if started is None else f"{monotonic() - started:.2f}s"
        with self._history_lock:
            history = list(self._history)
        # Read the tail before asking for the dump, which also goes to stderr.
        tail = super()._report(error)
        with self._dump_lock:
            # Checked in turn: the Server may exit while another report has the lock.
            exit_code = self._process.poll()
            if exit_code is None:
                state = "running"
                stacks = request_stack_dump(self._dump_trigger)
            else:
                state = f"exited {exit_code}"
                stacks = "(none: the Server has exited)"
        return "\n".join(
            [
                f"Stalled request: {_described(request)} after {waited}",
                f"Server process: {state}",
                "Earlier requests (method, path, seconds):",
                *(f"  {name} {seconds:.2f}" for name, seconds in history),
                tail,
                "Server stacks at the timeout:",
                stacks,
            ]
        )


def _await_ready(client, process, timeout, dump_trigger=None):
    """Poll the Server until it answers unauthenticated, or fail the test.

    With ``dump_trigger``, a Server that never answers is asked for its stacks, but
    only once the budget is spent: a probe must not use it up waiting for a dump.
    """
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
        pytest.fail(
            f"Server exited on startup: {server_stderr(process)}\n"
            f"Exit status: {process.returncode} ({process.returncode:#x})"
        )
    pytest.fail(
        f"Server did not start within {timeout:g} seconds "
        f"(last probe error: {last_error or 'none'})\n"
        f"Server stderr tail:\n{_stderr_tail(process.stderr_log)}"
        + (
            f"\nServer stacks at the timeout:\n{request_stack_dump(dump_trigger)}"
            if dump_trigger
            else ""
        )
    )
