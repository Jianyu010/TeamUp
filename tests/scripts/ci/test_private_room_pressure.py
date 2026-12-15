"""Regression checks for NP-29 workload generation and reporting."""

import asyncio

import pytest

from tests.scenarios.perf import private_room_pressure as pressure


def test_seed_changes_operations_and_overlapping_pools():
    plans = pressure._plans(7, 105)
    assert plans == pressure._plans(7, 105)
    other = {p.tag: p for p in pressure._plans(8, 105)}
    assert any(p.target != other[p.tag].target for p in plans)
    assert any(set(p.owners) != set(other[p.tag].owners) for p in plans)
    assert {p.target for p in plans} == {None, 0, 1}
    assert len([p for p in plans if p.owners[0] in {"red", "blue", "green"}]) > 100
    assert any("lost" in p.owners and p.target is not None for p in plans)


@pytest.mark.parametrize("fail_request", [True, False])
def test_failure_retains_bounded_replay_without_response_bodies(
    monkeypatch, fail_request
):
    async def incomplete(ws, plans, quick, counts, trace):
        counts.update(pressure.REQUIRED_TRANSITIONS)
        counts.update(public_reconnect=4, grace_closure=99)
        for i in range(120):
            trace.append(f"commit {i}")
        if fail_request:
            raise AssertionError("sensitive response")
        return [1.0]

    if fail_request:
        monkeypatch.setattr(pressure, "__file__", "relative/private_room_pressure.py")
    monkeypatch.setattr(pressure, "_exercise", incomplete)
    monkeypatch.setenv("TEAMUP_PRIVATE_PRESSURE_SEED", "42")
    with pytest.raises(pressure.BenchmarkFailure) as caught:
        asyncio.run(pressure.private_room_pressure(None, True, "weekly"))
    assert "seed=42" in str(caught.value)
    assert "sensitive response" not in str(caught.value)
    extra = caught.value.metrics[0]["extra"]
    assert extra["seed"] == 42
    assert extra["transition_counts"]["grace_closure"] == 100
    assert len(extra["trace_sample"]) == pressure.TRACE_LIMIT
    assert "commit 119" in extra["trace_sample"]
