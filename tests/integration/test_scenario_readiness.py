import asyncio
import json
import socket
import sys
from unittest.mock import Mock

import pytest
from teamup_client import ipc

from tests.scenarios._stack import _endpoint_stamp, _wait_for_windows_client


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


def test_client_exit_during_status_is_fatal(tmp_path, monkeypatch):
    path = tmp_path / "client.sock"
    path.touch()
    proc = Mock()
    proc.alive.side_effect = [True, False]
    proc.returncode.return_value = 17

    async def probe(*args):
        return {}

    monkeypatch.setattr(ipc, "call", probe)
    with pytest.raises(AssertionError, match="exited with status 17"):
        _wait_for_windows_client(path, None, proc, "fixture")


def test_hung_status_cannot_extend_deadline(tmp_path, monkeypatch):
    path = tmp_path / "client.sock"
    path.touch()

    async def probe(*args):
        await asyncio.Event().wait()

    monkeypatch.setattr(ipc, "call", probe)
    with pytest.raises(AssertionError, match="Timed out"):
        _wait_for_windows_client(path, None, Mock(), "fixture", 0.2)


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
