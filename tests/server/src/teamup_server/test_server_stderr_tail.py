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


class _StallingBody(httpx.SyncByteStream):
    def __iter__(self):
        yield b"data: first\n\n"
        raise httpx.ReadTimeout("stalled mid-stream")


class _StallingStreamTransport(httpx.BaseTransport):
    def handle_request(self, request):
        return httpx.Response(200, request=request, stream=_StallingBody())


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


@pytest.mark.parametrize("transport", [_TimeoutTransport, _StallingStreamTransport])
def test_stream_timeout_reports_the_tail_once(capsys, tmp_path, transport):
    """Both while the stream opens and while its body is read."""
    log = tmp_path / "server.stderr.log"
    log.write_text("last line\n", encoding="utf-8")
    with (
        _client(transport(), log) as client,
        pytest.raises(httpx.ReadTimeout) as failure,
        client.stream("GET", "/v1/events") as response,
    ):
        list(response.iter_lines())
    assert len(failure.value.__notes__) == 1
    assert capsys.readouterr().err.count("last line") == 1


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
