"""With the stall watcher armed, a read timeout says what stalled."""

import httpx
import pytest

from tests.server.src.teamup_server import _live_server
from tests.server.src.teamup_server._live_server import _TimedClient


class _Process:
    def __init__(self, returncode=None):
        self._returncode = returncode

    def poll(self):
        return self._returncode


class _TimeoutTransport(httpx.BaseTransport):
    def handle_request(self, request):
        if request.url.path == "/v1/answered":
            return httpx.Response(200, request=request)
        raise httpx.ReadTimeout("stalled", request=request)


def _client(tmp_path, process=None):
    client = _TimedClient(
        base_url="http://test",
        trust_env=False,
        transport=_TimeoutTransport(),
        stderr_path=tmp_path / "server.stderr.log",
    )
    client.watch(process or _Process(), tmp_path / "server.stall-dump")
    return client


@pytest.fixture(autouse=True)
def short_dump_wait(monkeypatch):
    # No child answers the trigger here.
    monkeypatch.setattr(_live_server, "_DUMP_WAIT_SECONDS", 0.1)


def test_report_names_the_request_without_its_query_body_or_token(capsys, tmp_path):
    (tmp_path / "server.stderr.log").write_text("last line\n", encoding="utf-8")
    with _client(tmp_path) as client:
        client.get("/v1/answered?q=private-query")
        with pytest.raises(httpx.ReadTimeout, match="stalled") as failure:
            client.post(
                "/v1/room-commands?q=private-query",
                json={"text": "private-body"},
                headers={"Authorization": "Bearer private-token"},
            )
    [report] = failure.value.__notes__
    assert "Stalled request: POST /v1/room-commands after" in report
    assert "  GET /v1/answered " in report
    assert "Server process: running" in report
    assert "last line" in report
    assert "no stack dump within 0.1 seconds" in report
    assert "private-" not in report
    assert report in capsys.readouterr().err
    assert (tmp_path / "server.stall-dump").exists()


def test_report_says_the_server_exited(tmp_path):
    with (
        _client(tmp_path, _Process(returncode=3)) as client,
        pytest.raises(httpx.ReadTimeout) as failure,
    ):
        client.get("/v1/inbox")
    assert "Server process: exited 3" in failure.value.__notes__[0]


def test_a_streamed_request_is_reported_too(tmp_path):
    with (
        _client(tmp_path) as client,
        pytest.raises(httpx.ReadTimeout) as failure,
        client.stream("GET", "/v1/events"),
    ):
        pass
    assert "Stalled request: GET /v1/events after" in failure.value.__notes__[0]


def test_an_answered_request_stays_quiet(capsys, tmp_path):
    with _client(tmp_path) as client:
        assert client.get("/v1/answered").status_code == 200
    assert capsys.readouterr().err == ""
    assert not (tmp_path / "server.stall-dump").exists()
