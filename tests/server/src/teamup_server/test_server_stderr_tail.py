"""A read timeout carries the tail of the Server's stderr."""

import httpx
import pytest

from tests.server.src.teamup_server._live_server import _TailClient


class _TimeoutTransport(httpx.BaseTransport):
    def handle_request(self, request):
        raise httpx.ReadTimeout("stalled", request=request)


class _AnsweringTransport(httpx.BaseTransport):
    def handle_request(self, request):
        return httpx.Response(200, request=request)


def _client(transport, stderr_path):
    return _TailClient(
        base_url="http://test",
        trust_env=False,
        transport=transport,
        stderr_path=stderr_path,
    )


def test_read_timeout_reports_the_server_stderr_tail(capsys, tmp_path):
    log = tmp_path / "server.stderr.log"
    log.write_text("first line\nlast line\n", encoding="utf-8")
    with _client(_TimeoutTransport(), log) as client, pytest.raises(httpx.ReadTimeout):
        client.get("/v1/inbox")
    report = capsys.readouterr().err
    assert "Server stderr tail:" in report
    assert "last line" in report


def test_read_timeout_survives_a_missing_stderr_file(capsys, tmp_path):
    log = tmp_path / "absent.log"
    with _client(_TimeoutTransport(), log) as client, pytest.raises(httpx.ReadTimeout):
        client.get("/v1/inbox")
    assert "(unavailable)" in capsys.readouterr().err


def test_an_answered_request_stays_quiet(capsys, tmp_path):
    log = tmp_path / "server.stderr.log"
    log.write_text("noise\n", encoding="utf-8")
    with _client(_AnsweringTransport(), log) as client:
        assert client.get("/v1/inbox").status_code == 200
    assert capsys.readouterr().err == ""
