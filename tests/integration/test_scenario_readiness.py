import asyncio
import json
import socket
import subprocess
import sys
import threading
import time
import traceback
from contextlib import closing
from unittest.mock import Mock

import pytest
from teamup_client import ipc

from tests._env import PROCESS_START_TIMEOUT
from tests.scenarios import _stack
from tests.scenarios._stack import (
    WaitTimeout,
    _endpoint_stamp,
    _wait_for_windows_client,
    _wait_for_windows_public_client,
)


def test_stale_endpoint_is_never_probed(tmp_path, monkeypatch):
    path = tmp_path / "client.sock"
    path.write_text("old")
    call = Mock()
    monkeypatch.setattr(ipc, "call", call)
    with pytest.raises(AssertionError, match="Timed out"):
        _wait_for_windows_client(path, _endpoint_stamp(path), Mock(), "fixture", 0.15)
    call.assert_not_called()


def test_endpoint_must_recover_and_remain_stable(tmp_path, monkeypatch):
    path = tmp_path / "client.sock"
    path.write_text("{")
    public_call = ipc.call
    attempts = []

    async def probe(endpoint, key, method, params):
        assert (endpoint, key, method, params) == (
            path,
            "fixture",
            "binding_status",
            {},
        )
        attempts.append(len(attempts) + 1)
        if len(attempts) <= 2:
            if sys.platform == "win32":
                with pytest.raises(ipc.ClientError):
                    await public_call(endpoint, key, method, params)
            if len(attempts) == 1:
                path.write_text(json.dumps(descriptor))
            raise ipc.ClientError("unavailable", "not ready")
        if len(attempts) == 3:
            replacement = tmp_path / "new"
            replacement.write_text(json.dumps(descriptor))
            replacement.replace(path)
        return {}

    async def restart():
        _wait_for_windows_client(path, None, Mock(), "fixture", 5)

    with socket.socket() as reserved:
        reserved.bind(("127.0.0.1", 0))
        descriptor = {
            "version": 1,
            "port": reserved.getsockname()[1],
            "token": "x" * 32,
        }
        monkeypatch.setattr(ipc, "call", probe)
        asyncio.run(restart())
    assert attempts == [1, 2, 3, 4]


def test_an_answer_from_a_replaced_endpoint_is_forgotten(tmp_path, monkeypatch):
    path = tmp_path / "client.sock"
    path.write_text("first")
    answers = [ipc.ClientError("unauthorized", "refused"), None]

    async def probe(*_):
        answer = answers.pop(0)
        if answer is not None:
            replacement = tmp_path / "new"
            replacement.write_text("second")
            replacement.replace(path)
            raise answer

    monkeypatch.setattr(ipc, "call", probe)
    status = _wait_for_windows_client(
        path, None, Mock(), "fixture", 5, ready_when_endpoint_answers=True
    )
    assert status == "ok"
    assert not answers


def test_client_exit_during_status_is_fatal(tmp_path, monkeypatch):
    path = tmp_path / "client.sock"
    path.touch()
    proc = Mock()
    proc.alive.side_effect = [True, False]
    proc.returncode.return_value = 17

    async def probe(*args):
        return {}

    monkeypatch.setattr(ipc, "call", probe)
    with pytest.raises(AssertionError, match="^process_exited$"):
        _wait_for_windows_client(path, None, proc, "fixture")


def test_hung_status_cannot_extend_deadline(tmp_path, monkeypatch):
    path = tmp_path / "client.sock"
    path.touch()

    async def probe(*args):
        await asyncio.Event().wait()

    monkeypatch.setattr(ipc, "call", probe)
    start = time.monotonic()
    with pytest.raises(AssertionError, match="call_hung"):
        _wait_for_windows_client(path, None, Mock(), "fixture", 0.2)
    assert time.monotonic() - start < _stack.allow(0.8)


@pytest.mark.parametrize(
    "code,allow,condition",
    [
        ("member_identity_changed", False, "fresh"),
        ("unauthorized", True, "fresh"),
        ("unavailable", True, "fresh"),
        ("member_identity_changed", True, "stale"),
        ("member_identity_changed", True, "replaced"),
        ("member_identity_changed", True, "dead"),
        ("member_identity_changed", True, "fresh"),
    ],
)
def test_identity_error_requires_explicit_live_restart(
    tmp_path, monkeypatch, code, allow, condition
):
    path = tmp_path / "client.sock"
    path.touch()
    previous = _endpoint_stamp(path) if condition == "stale" else None
    proc = Mock()
    proc.alive.return_value = True
    calls = []

    async def probe(endpoint, key, method, params):
        assert (endpoint, key, method, params) == (
            path,
            "fixture",
            "binding_status",
            {},
        )
        calls.append(method)
        if condition == "dead":
            proc.alive.return_value = False
        if condition == "replaced":
            replacement = tmp_path / "new"
            replacement.touch()
            replacement.replace(path)
        raise ipc.ClientError(code, "fixture")

    monkeypatch.setattr(ipc, "call", probe)

    def wait():
        _wait_for_windows_client(
            path,
            previous,
            proc,
            "fixture",
            0.3,
            accept=("member_identity_changed",) if allow else (),
        )

    if code == "member_identity_changed" and allow and condition == "fresh":
        wait()
    else:
        with pytest.raises(
            AssertionError, match="exited" if condition == "dead" else "Timed out"
        ):
            wait()
    assert bool(calls) == (condition != "stale")


@pytest.mark.parametrize(
    "category",
    [
        "no_endpoint",
        "stale_endpoint",
        "unstable_endpoint",
        "unauthorized",
        "unavailable",
        "identity_changed_not_accepted",
        "call_hung",
        "process_exited",
    ],
)
def test_last_failure_only(category, tmp_path, monkeypatch, capsys):
    path = tmp_path / "client.sock"
    stamp = None if category == "no_endpoint" else (1, 2)
    previous = stamp if category == "stale_endpoint" else None
    proc = Mock()
    proc.alive.return_value = category != "process_exited"
    calls = []

    async def probe(*args):
        nonlocal stamp
        calls.append(True)
        if category == "call_hung":
            await asyncio.Event().wait()
        if category == "unstable_endpoint":
            stamp = (stamp[0], stamp[1] + 1)
            return {}
        code = {
            "unauthorized": "unauthorized",
            "identity_changed_not_accepted": "member_identity_changed",
        }.get(category, "SECRET_CODE")
        raise ipc.ClientError(code, "SECRET_MESSAGE")

    monkeypatch.setattr(_stack, "_endpoint_stamp", lambda _: stamp)
    monkeypatch.setattr(ipc, "call", probe)
    with pytest.raises(AssertionError) as caught:
        _wait_for_windows_client(path, previous, proc, "SECRET_KEY", 0.2)
    expected = f"Timed out after {_stack.allow(0.2)}s waiting for client socket: {category}"
    wrong = {"unauthorized", "identity_changed_not_accepted", "process_exited"}
    assert type(caught.value) is (AssertionError if category in wrong else WaitTimeout)
    assert str(caught.value) == (category if category == "process_exited" else expected)
    assert bool(calls) == (
        category not in {"no_endpoint", "stale_endpoint", "process_exited"}
    )
    assert caught.value.__context__ is None
    assert "SECRET" not in str(capsys.readouterr())


def test_only_last_category_survives(tmp_path, monkeypatch):
    path = tmp_path / "client.sock"
    path.touch()
    calls = []

    async def probe(*args):
        calls.append(True)
        if len(calls) == 1:
            raise ipc.ClientError("unauthorized", "private")
        raise OSError("private")

    monkeypatch.setattr(ipc, "call", probe)
    with pytest.raises(AssertionError) as caught:
        _wait_for_windows_client(path, None, Mock(), "fixture", 0.3)
    assert len(calls) > 1
    assert (
        str(caught.value)
        == f"Timed out after {_stack.allow(0.3)}s waiting for client socket: unavailable"
    )


def test_unexpected_error_is_sanitized(tmp_path, monkeypatch, capsys):
    path = tmp_path / "client.sock"
    path.touch()

    async def probe(*args):
        raise RuntimeError("RAW_SENTINEL")

    monkeypatch.setattr(ipc, "call", probe)
    with pytest.raises(
        AssertionError, match="^Client readiness failed: unavailable$"
    ) as caught:
        _wait_for_windows_client(path, None, Mock(), "fixture")
    assert "RAW_SENTINEL" not in "".join(traceback.format_exception(caught.value))
    assert "RAW_SENTINEL" not in str(capsys.readouterr())


@pytest.mark.parametrize(
    "signal",
    [
        asyncio.CancelledError,
        KeyboardInterrupt,
        SystemExit,
        GeneratorExit,
        BaseException,
    ],
)
def test_worker_signal_is_sanitized(tmp_path, monkeypatch, capsys, signal):
    path = tmp_path / "client.sock"
    path.touch()
    sentinel = "synthetic-private-" + "marker"
    leaks = []

    def hook(args):
        leaks.append(sentinel in str(args.exc_value))

    async def probe(*args):
        raise signal(sentinel)

    monkeypatch.setattr(threading, "excepthook", hook)
    monkeypatch.setattr(ipc, "call", probe)
    with pytest.raises(BaseException) as caught:
        _wait_for_windows_client(path, None, Mock(), "fixture", 1)
    assert leaks == []
    expected = signal if signal in (KeyboardInterrupt, SystemExit) else AssertionError
    assert type(caught.value) is expected
    if expected is AssertionError:
        assert str(caught.value) == "Client readiness failed: unavailable"
    assert caught.value.__context__ is caught.value.__cause__ is None
    assert sentinel not in "".join(traceback.format_exception(caught.value))
    assert sentinel not in str(capsys.readouterr())


@pytest.mark.parametrize(
    "signal", [asyncio.CancelledError, GeneratorExit, BaseException]
)
def test_private_probe_failure_keeps_caller_running(tmp_path, monkeypatch, signal):
    path = tmp_path / "client.sock"
    path.touch()

    async def probe(*args):
        raise signal("private probe")

    async def caller():
        task = asyncio.current_task()
        assert task is not None
        with pytest.raises(
            AssertionError, match="^Client readiness failed: unavailable$"
        ):
            _wait_for_windows_client(path, None, Mock(), "fixture", 1)
        await asyncio.sleep(0)
        assert asyncio.current_task() is task
        assert not task.cancelled() and task.cancelling() == 0

    monkeypatch.setattr(ipc, "call", probe)
    asyncio.run(caller())


def test_posix_keeps_socket_predicate(monkeypatch, tmp_path):
    dev = Mock()
    dev.name = "fixture"
    dev.socket_path = tmp_path / "client.sock"
    wait = Mock()
    monkeypatch.setattr(_stack, "sys", Mock(platform="darwin"))
    monkeypatch.setattr(_stack, "command", lambda *_: ([], {}))
    monkeypatch.setattr(_stack, "wait_for", wait)
    monkeypatch.setattr(
        _stack, "_endpoint_stamp", lambda _: pytest.fail("Windows path")
    )
    assert _stack.Developer.start(dev) is dev
    wait.assert_called_once_with(
        dev.socket_path.is_socket,
        dev.proc,
        timeout=PROCESS_START_TIMEOUT,
        what="client socket",
    )


def test_join_and_attempt_share_deadline(monkeypatch, tmp_path):
    # Simulate a startup 0.25s short of the limit and a worker that finishes at it.
    limit = _stack.allow(20)
    path = tmp_path / "client.sock"
    path.touch()
    now = [10.0]
    clock = Mock()
    clock.monotonic.side_effect = lambda: now[0]
    budgets = []
    real_timeout = asyncio.timeout

    def timed(seconds):
        budgets.append(seconds)
        return real_timeout(seconds)

    async def probe(*args):
        now[0] = 10.0 + limit
        return {}

    class Worker:
        def __init__(self, target, daemon):
            self.target = target

        def start(self):
            now[0] += limit - 0.25

        def join(self, seconds):
            budgets.append(seconds)
            self.target()

        def is_alive(self):
            return False

    monkeypatch.setattr(_stack, "time", clock)
    monkeypatch.setattr(_stack, "threading", Mock(Thread=Worker))
    monkeypatch.setattr(_stack, "asyncio", Mock(wraps=asyncio, timeout=timed))
    monkeypatch.setattr(ipc, "call", probe)
    with pytest.raises(
        WaitTimeout,
        match=f"^Timed out after {limit}s waiting for client socket: call_hung$",
    ):
        _wait_for_windows_client(path, None, Mock(), "fixture")
    assert budgets == [0.25, 0.25]


def _ask_public_client(path, previous, timeout):
    _wait_for_windows_public_client(
        path, previous, Mock(), ["client"], path.with_name("client.json"), {}, timeout
    )


@pytest.mark.parametrize("first", ["timeout", "refused", "replaced"])
def test_a_public_client_is_asked_again_until_it_answers(tmp_path, monkeypatch, first):
    path = tmp_path / "client.sock"
    path.touch()
    asked = []

    def ask(argv, **options):
        asked.append(argv)
        if len(asked) == 1:
            if first == "timeout":
                raise subprocess.TimeoutExpired(argv, options["timeout"])
            if first == "replaced":
                replacement = tmp_path / "new"
                replacement.write_text("new")
                replacement.replace(path)
        refused = first == "refused" and len(asked) == 1
        return subprocess.CompletedProcess(argv, 1 if refused else 0)

    monkeypatch.setattr(_stack, "run_process", ask)
    _ask_public_client(path, None, 5)
    expected = ["client", "sessions", "--config", str(tmp_path / "client.json")]
    assert asked == [expected, expected]


@pytest.mark.parametrize("endpoint", ["silent", "stale", "absent"])
def test_a_public_client_that_never_answers_fails_at_the_deadline(
    tmp_path, monkeypatch, endpoint
):
    path = tmp_path / "client.sock"
    if endpoint != "absent":
        path.touch()
    asked = []

    def ask(argv, **options):
        asked.append(argv)
        if endpoint == "silent":
            raise subprocess.TimeoutExpired(argv, options["timeout"])
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(_stack, "run_process", ask)
    previous = _endpoint_stamp(path) if endpoint == "stale" else None
    with pytest.raises(WaitTimeout, match="a listening Client daemon"):
        _ask_public_client(path, previous, 0.3)
    assert bool(asked) == (endpoint == "silent")


def test_windows_asks_the_cli_without_a_binding_and_ipc_with_one(monkeypatch):
    # Select the Windows fixture branch only. The daemon, the owner CLI and
    # public IPC use the host's real transport, including on POSIX.
    with closing(_stack.Workspace()) as ws:
        server = _stack.Server(ws, {})
        dev = _stack.Developer(ws, "late", server, bindings=0, notify=False)
        server.keys = {dev.name: dev.enrollment_key}
        server.start()
        monkeypatch.setattr(
            _stack, "sys", Mock(platform="win32", executable=sys.executable)
        )
        with monkeypatch.context() as unbound:
            answers = []
            public_cli = _stack.run_process

            def ask(argv, **options):
                result = public_cli(argv, **options)
                answers.append((argv[-3:], result.returncode))
                return result

            unbound.setattr(_stack, "run_process", ask)
            unbound.setattr(ipc, "call", Mock(side_effect=AssertionError("no binding")))
            dev.start()
            assert answers[-1] == (["sessions", "--config", str(dev.config_path)], 0)
            assert dev.proc.alive()
        dev.stop()

        dev.bindings.append(dev._init_binding(0))
        config = json.loads(dev.config_path.read_text())
        config["bindings"] = dev.bindings
        dev.config_path.write_text(json.dumps(config))
        public_call = ipc.call
        verified = []

        async def observe(endpoint, key, method, params):
            result = await public_call(endpoint, key, method, params)
            verified.append(
                (method, key == dev.binding_key, endpoint == dev.socket_path)
            )
            return result

        monkeypatch.setattr(ipc, "call", observe)
        dev.start()
        assert verified == [("binding_status", True, True)]


def test_a_public_client_probe_ends_by_the_readiness_deadline(tmp_path, monkeypatch):
    path = tmp_path / "client.sock"
    path.touch()
    seen = []

    def ask(argv, **options):
        seen.append(options)
        raise subprocess.TimeoutExpired(argv, options["timeout"])

    monkeypatch.setattr(_stack, "run_process", ask)
    with pytest.raises(AssertionError, match="a listening Client daemon"):
        _ask_public_client(path, None, 0.5)
    assert seen
    # Well below the usual 15 s. Not compared with 0.5: the clock difference rounds.
    assert all(0 < options["timeout"] < _stack.allow(1) for options in seen)
    assert all(options["stdin"] is subprocess.DEVNULL for options in seen)


@pytest.mark.parametrize(("alive", "kind"), [(True, WaitTimeout), (False, AssertionError)])
def test_a_server_that_never_listens_ran_out_of_time_unless_it_exited(
    monkeypatch, tmp_path, alive, kind
):
    child = Mock()
    child.name = "server"
    child.alive.return_value = alive
    child.text.return_value = "still starting"
    ws = Mock()
    ws.spawn.return_value = child
    monkeypatch.setattr(_stack, "tcp_ready", lambda _: False)
    monkeypatch.setattr(_stack, "PROCESS_START_TIMEOUT", 0.1)
    with pytest.raises(AssertionError, match="still starting") as caught:
        _stack.Server(ws, {}, db=tmp_path / "server.db").start()
    assert type(caught.value) is kind
