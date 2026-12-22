"""The NP-28 failure row must identify even exceptions without a message."""

import asyncio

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
