"""The Server start wait is its own budget and still fails a real hang."""

import httpx
import pytest

from tests.server.src.teamup_server._live_server import (
    SERVER_REQUEST_TIMEOUT,
    SERVER_STARTUP_TIMEOUT,
    _await_ready,
)


class _Process:
    returncode = 1

    def __init__(self, returncode=None, stderr_log="missing.log"):
        self._returncode = returncode
        self.stderr_log = stderr_log

    def poll(self):
        return self._returncode


class _Client:
    """Answers 401 once the listed transport errors have been raised."""

    def __init__(self, failures=(), status=401):
        self._failures = list(failures)
        self._status = status
        self.attempts = 0
        self.timeouts = []

    def get(self, path, *, timeout):
        self.attempts += 1
        self.timeouts.append(timeout)
        if self._failures:
            raise self._failures.pop(0)
        return httpx.Response(
            self._status, request=httpx.Request("GET", f"http://test{path}")
        )


def test_startup_wait_keeps_polling_through_transport_errors():
    client = _Client(
        [
            httpx.ConnectError("refused"),
            httpx.ReadTimeout("accepted but silent"),
            httpx.RemoteProtocolError("closed early"),
        ]
    )
    _await_ready(client, _Process(), 5.0)
    assert client.attempts == 4


def test_startup_wait_fails_when_the_server_never_answers():
    client = _Client([httpx.ReadTimeout("silent")] * 1000)
    with pytest.raises(pytest.fail.Exception) as failure:
        _await_ready(client, _Process(), 0.2)
    assert "did not start within 0.2 seconds" in str(failure.value)
    assert "last probe error: ReadTimeout" in str(failure.value)


def test_a_probe_never_outlasts_the_startup_budget():
    short = _Client()
    _await_ready(short, _Process(), 0.5)
    assert 0 < short.timeouts[0] <= 0.5
    long = _Client()
    _await_ready(long, _Process(), SERVER_STARTUP_TIMEOUT)
    assert long.timeouts == [SERVER_REQUEST_TIMEOUT]


def test_startup_wait_fails_when_the_server_exits(tmp_path):
    log = tmp_path / "server.stderr.log"
    log.write_text("boom\n", encoding="utf-8")
    process = _Process(returncode=1, stderr_log=log)
    with pytest.raises(pytest.fail.Exception, match="Server exited on startup: boom"):
        _await_ready(_Client(), process, 5.0)


def test_startup_budget_is_separate_from_the_request_budget():
    assert SERVER_STARTUP_TIMEOUT > SERVER_REQUEST_TIMEOUT
    assert SERVER_REQUEST_TIMEOUT == 5.0
