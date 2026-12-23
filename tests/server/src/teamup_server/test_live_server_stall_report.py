"""With the stall watcher armed, a read timeout says what stalled."""

import threading
import time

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
    [report] = failure.value.__notes__
    assert "Server process: exited 3" in report
    assert "(none: the Server has exited)" in report
    # Nothing is left to answer, so the report neither asks nor waits.
    assert not (tmp_path / "server.stall-dump").exists()


def test_reports_of_concurrent_timeouts_take_turns(monkeypatch, tmp_path):
    active, most, guard = 0, 0, threading.Lock()

    def dump(trigger):
        nonlocal active, most
        with guard:
            active += 1
            most = max(most, active)
        time.sleep(0.05)
        with guard:
            active -= 1
        return "stacks"

    monkeypatch.setattr(_live_server, "request_stack_dump", dump)
    failures = []

    def stall():
        with pytest.raises(httpx.ReadTimeout) as failure:
            client.get("/v1/inbox")
        failures.append(failure.value.__notes__)

    with _client(tmp_path) as client:
        threads = [threading.Thread(target=stall) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
    assert most == 1
    assert [len(notes) for notes in failures] == [1] * 4


def test_a_request_finishing_during_a_report_does_not_break_it(tmp_path):
    class Growing(_live_server.deque):
        """Another thread's request completes while the report reads the history."""

        def __iter__(self):
            for item in super().__iter__():
                thread = threading.Thread(target=client.get, args=("/v1/answered",))
                thread.start()
                thread.join(timeout=0.2)
                started.append(thread)
                yield item

    started = []
    with _client(tmp_path) as client:
        client._history = Growing(maxlen=10)
        client.get("/v1/answered")
        client.get("/v1/answered")
        with pytest.raises(httpx.ReadTimeout) as failure:
            client.get("/v1/inbox")
        for thread in started:
            thread.join(timeout=10)
    assert failure.value.__notes__[0].count("  GET /v1/answered ") == 2


def test_a_streamed_request_is_reported_too(tmp_path):
    with (
        _client(tmp_path) as client,
        pytest.raises(httpx.ReadTimeout) as failure,
        client.stream("GET", "/v1/events"),
    ):
        pass
    assert "Stalled request: GET /v1/events after" in failure.value.__notes__[0]


def test_a_server_that_exits_while_a_report_waits_its_turn_is_not_asked(tmp_path):
    process, done = _Process(), []

    def stall():
        with pytest.raises(httpx.ReadTimeout) as failure:
            client.get("/v1/inbox")
        done.append(failure.value.__notes__[0])

    with _client(tmp_path, process) as client:
        waiting = threading.Event()

        class Lock:
            def __enter__(self):
                waiting.set()
                lock.acquire()

            def __exit__(self, *_):
                lock.release()

        lock = threading.Lock()
        client._dump_lock = Lock()
        with lock:
            thread = threading.Thread(target=stall)
            thread.start()
            assert waiting.wait(timeout=10)
            process._returncode = 3
        thread.join(timeout=10)
    assert "Server process: exited 3" in done[0]
    assert not (tmp_path / "server.stall-dump").exists()


@pytest.mark.parametrize("path", ["/v1/body", "/v1/moved"])
def test_a_timeout_in_the_body_or_after_a_redirect_is_reported_in_full(path, tmp_path):
    class Body(httpx.SyncByteStream):
        def __iter__(self):
            yield b"first"
            raise httpx.ReadTimeout("stalled")  # raised without a request, as httpcore's is

    def handle(request):
        if request.url.path == "/v1/moved":
            return httpx.Response(307, headers={"Location": "/v1/body"})
        return httpx.Response(200, stream=Body())

    with (
        _TimedClient(
            base_url="http://test",
            trust_env=False,
            transport=httpx.MockTransport(handle),
            stderr_path=tmp_path / "server.stderr.log",
            follow_redirects=True,
        ) as client,
        pytest.raises(httpx.ReadTimeout) as failure,
    ):
        client.watch(_Process(), tmp_path / "server.stall-dump")
        client.get(path)
    [report] = failure.value.__notes__
    assert "Stalled request: GET /v1/body after" in report
    assert "an unknown time" not in report


def test_readiness_probes_never_wait_for_a_dump(monkeypatch, tmp_path):
    asked = []
    monkeypatch.setattr(
        _live_server, "request_stack_dump", lambda path: asked.append(path) or "stacks"
    )
    probes = []

    def handle(request):
        probes.append(request)
        if len(probes) < 3:
            raise httpx.ReadTimeout("still starting", request=request)
        return httpx.Response(401)

    process = _Process()
    process.stderr_log = tmp_path / "server.stderr.log"
    trigger = tmp_path / "server.stall-dump"

    def client(handler):
        return _TimedClient(
            base_url="http://test",
            transport=httpx.MockTransport(handler),
            stderr_path=process.stderr_log,
        )

    with client(handle) as starting:
        _live_server._await_ready(starting, process, 5.0, trigger)
    assert len(probes) == 3 and asked == []

    def never(request):
        raise httpx.ReadTimeout("still starting", request=request)

    # A Server that never answers is asked once, after its budget is spent.
    with client(never) as stuck, pytest.raises(pytest.fail.Exception, match="stacks"):
        _live_server._await_ready(stuck, process, 0.1, trigger)
    assert asked == [trigger]


def test_an_answered_request_stays_quiet(capsys, tmp_path):
    with _client(tmp_path) as client:
        assert client.get("/v1/answered").status_code == 200
    assert capsys.readouterr().err == ""
    assert not (tmp_path / "server.stall-dump").exists()
