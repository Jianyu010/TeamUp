"""The NP-28 failure row must identify even exceptions without a message."""

import asyncio

import httpx
import pytest

from tests.scenarios.perf import codex_batching as batching


@pytest.mark.parametrize("failure", [TimeoutError, AssertionError])
def test_batching_names_failed_phase_and_error(monkeypatch, failure):
    closed = []

    class Workspace:
        def __init__(self, prefix):
            self.prefix = prefix

        def logs(self, limit):
            return ""

        def close(self):
            closed.append(self.prefix)

    async def sample(work, load, profile, mark):
        if load.name == "single-room":
            return [{"name": "completed"}]
        mark("phase 2/2 drain")
        raise failure

    monkeypatch.setattr(batching._stack, "Workspace", Workspace)
    monkeypatch.setattr(batching, "sample", sample)
    with pytest.raises(batching.BenchmarkFailure) as caught:
        asyncio.run(batching.batching(None, False, "weekly"))

    assert "NP-28 shared-rooms" in str(caught.value)
    assert "phase 2/2 drain" in str(caught.value)
    assert failure.__name__ in str(caught.value)
    assert "s elapsed" in str(caught.value)
    assert caught.value.metrics == [{"name": "completed"}]
    assert closed == ["tu-codex-", "tu-codex-"]


@pytest.mark.parametrize(
    "error",
    [
        httpx.ReadTimeout(""),
        httpx.ConnectError("refused"),
        httpx.ReadError("reset"),
        httpx.HTTPStatusError(
            "login failed",
            request=httpx.Request("POST", "https://example.invalid/login"),
            response=httpx.Response(403),
        ),
    ],
)
def test_http_failure_keeps_error_verdict_and_stage(monkeypatch, error):
    async def sample(work, load, profile, mark):
        mark("phase 1/1 arrivals")
        raise error

    monkeypatch.setattr(batching, "sample", sample)
    with pytest.raises(type(error)) as caught:
        asyncio.run(batching.batching(None, False, "weekly"))

    assert caught.value is error
    [detail] = caught.value.__notes__
    assert "NP-28 single-room" in detail
    assert "phase 1/1 arrivals" in detail
    assert type(error).__name__ in detail
    assert "s elapsed" in detail


@pytest.mark.parametrize(
    "error",
    [
        KeyError("synthetic payload"),
        ValueError("synthetic payload"),
        OSError("synthetic payload"),
    ],
)
def test_unexpected_failure_notes_stage_without_copying_payload(monkeypatch, error):
    async def sample(work, load, profile, mark):
        mark("login")
        raise error

    monkeypatch.setattr(batching, "sample", sample)
    with pytest.raises(type(error)) as caught:
        asyncio.run(batching.batching(None, False, "weekly"))
    assert caught.value is error
    (note,) = error.__notes__
    assert "NP-28 single-room at login" in note and type(error).__name__ in note
    assert "synthetic payload" not in note


def test_workspace_setup_failure_keeps_error_verdict(monkeypatch):
    def unavailable(**kwargs):
        raise OSError("synthetic path")

    monkeypatch.setattr(batching._stack, "Workspace", unavailable)
    with pytest.raises(OSError) as caught:
        asyncio.run(batching.batching(None, False, "weekly"))
    (note,) = caught.value.__notes__
    assert "NP-28 single-room at Server setup" in note and "synthetic path" not in note
