"""A brief reader must not stop a Windows Client from replacing its stale endpoint (#626)."""

import sys
import tempfile
import threading
from pathlib import Path

import pytest
from teamup_client import _local


class FlakyPath:
    """A path whose unlink fails with the given errors before it succeeds."""

    def __init__(self, *errors):
        self.errors = list(errors)
        self.calls = 0

    def unlink(self, missing_ok=False):
        self.calls += 1
        if self.errors:
            raise self.errors.pop(0)


def windows_error(winerror):
    error = PermissionError(13, "Access is denied")
    error.winerror = winerror
    return error


def test_sharing_violation_is_retried_until_the_reader_closes():
    path = FlakyPath(windows_error(32), windows_error(32))

    _local._unlink_stale_endpoint(path)

    assert path.calls == 3


def test_access_denied_is_not_retried():
    path = FlakyPath(windows_error(5))

    with pytest.raises(PermissionError) as raised:
        _local._unlink_stale_endpoint(path)

    assert raised.value.winerror == 5
    assert path.calls == 1


def test_permission_error_without_winerror_is_not_retried():
    path = FlakyPath(PermissionError(13, "Permission denied"))

    with pytest.raises(PermissionError):
        _local._unlink_stale_endpoint(path)

    assert path.calls == 1


def test_sharing_violation_past_the_bound_is_raised(monkeypatch):
    monkeypatch.setattr(_local, "STALE_ENDPOINT_UNLINK_SECONDS", 0.2)
    path = FlakyPath(*(windows_error(32) for _ in range(1000)))

    with pytest.raises(PermissionError) as raised:
        _local._unlink_stale_endpoint(path)

    assert raised.value.winerror == 32
    assert 1 < path.calls < 1000


def hold_open(path, seconds, opened):
    with path.open("rb"):
        opened.set()
        threading.Event().wait(seconds)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows sharing semantics")
@pytest.mark.parametrize("held, removed", [(0.2, True), (2.0, False)])
def test_reader_holding_the_stale_endpoint(held, removed):
    with tempfile.TemporaryDirectory() as name:
        path = Path(name) / "client.sock"
        path.write_bytes(b"stale")
        opened = threading.Event()
        reader = threading.Thread(target=hold_open, args=(path, held, opened))
        reader.start()
        try:
            assert opened.wait(5)
            if removed:
                _local._unlink_stale_endpoint(path)
                assert not path.exists()
            else:
                with pytest.raises(PermissionError) as raised:
                    _local._unlink_stale_endpoint(path)
                assert raised.value.winerror == 32
                assert path.read_bytes() == b"stale"
        finally:
            reader.join()
