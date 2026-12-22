"""A request that times out reports which request stalled and the Server's stderr."""

import httpx
import pytest
from _live_server import _TimedClient


class _Process:
    def __init__(self, returncode=None):
        self._returncode = returncode

    def poll(self):
        return self._returncode


class _TimeoutTransport(httpx.BaseTransport):
    def handle_request(self, request):
        raise httpx.ReadTimeout("stalled", request=request)


class _AnsweringTransport(httpx.BaseTransport):
    def handle_request(self, request):
        return httpx.Response(200, request=request)


def _client(transport, process=None, stderr_path="missing.log", dump_trigger=None):
    return _TimedClient(
        base_url="http://test",
        trust_env=False,
        transport=transport,
        process=process or _Process(),
        stderr_path=stderr_path,
        dump_trigger=dump_trigger,
    )


def test_read_timeout_reports_the_stalled_request_and_the_recent_timings(capsys):
    client = _client(_TimeoutTransport())
    try:
        with pytest.raises(httpx.ReadTimeout):
            client.post("/v1/rooms/room/messages", json={"text": "hello"})
        with pytest.raises(httpx.ReadTimeout):
            client.get("/v1/inbox")
    finally:
        client.close()
    report = capsys.readouterr().err
    assert "Stalled request: POST /v1/rooms/room/messages" in report
    assert "Request path: write (takes the in-process write lock)" in report
    assert "Stalled request: GET /v1/inbox" in report
    assert "Request path: read" in report
    assert "Server process: running" in report
    assert report.count("Recent requests (method, path, seconds):") == 2
    assert "Server stderr tail:" in report
    assert "(unavailable)" in report


def test_read_timeout_reports_the_server_stderr_tail(capsys, tmp_path):
    log = tmp_path / "server.stderr.log"
    log.write_text("first line\nsecond line\nlast line\n", encoding="utf-8")
    client = _client(_TimeoutTransport(), stderr_path=log)
    try:
        with pytest.raises(httpx.ReadTimeout):
            client.get("/v1/inbox")
    finally:
        client.close()
    report = capsys.readouterr().err
    assert "Server stderr tail:" in report
    assert "last line" in report


def test_read_timeout_asks_the_child_for_a_stack_dump(tmp_path):
    trigger = tmp_path / "server.stall-dump"
    client = _client(_TimeoutTransport(), dump_trigger=trigger)
    try:
        with pytest.raises(httpx.ReadTimeout):
            client.get("/v1/inbox")
    finally:
        client.close()
    assert trigger.exists()


def test_read_timeout_reports_an_exited_server(capsys):
    with (
        _client(_TimeoutTransport(), _Process(returncode=3)) as client,
        pytest.raises(httpx.ReadTimeout),
    ):
        client.get("/v1/inbox")
    assert "Server process: exited 3" in capsys.readouterr().err


def test_an_answered_request_records_its_timing_without_a_report(capsys):
    with _client(_AnsweringTransport()) as client:
        assert client.get("/v1/inbox").status_code == 200
    assert capsys.readouterr().err == ""
