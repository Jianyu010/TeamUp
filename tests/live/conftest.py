"""Gating, evidence and pacing for the live harness.

Every test in this directory except ``test_live_redaction.py`` reaches a real
workspace or tenant, so it is gated on ``TEAMUP_LIVE=1``. Without that variable
each one is recorded as not run and can never be a pass. The directory also
writes one redacted evidence record per machine at session finish.

Architecture fails if any ``tests/live/test_*.py`` file contributes no collected
test, even when pytest succeeds. Keep helpers in files such as ``_support.py``.
The job requires every redaction test to pass and every other test to skip
because ``TEAMUP_LIVE`` is unset. The filename determines the gate.
"""

import os
from pathlib import Path

import pytest

from tests.live._live_support import (
    IDENTITY_VARIABLE,
    LIVE_VARIABLE,
    NOT_RUN_REASON,
    REDACTION_MODULE,
    REDACTOR,
    EvidenceWriter,
    LiveError,
    LiveSession,
    LiveState,
    configuration,
    evidence_directory,
    identity_label,
    identity_mode,
    instrumented,
    live_logger,
    machine_record,
    redacted_logging,
    scrub_report,
    utc_stamp,
)

_HERE = Path(__file__).resolve().parent
_STATE = None


def _state():
    """The run's observations, shared by the hooks and the fixtures."""
    global _STATE
    if _STATE is None:
        _STATE = LiveState()
        _STATE.started = utc_stamp()
        _STATE.identity = (os.environ.get(IDENTITY_VARIABLE) or "labels").strip()
    return _STATE


def _is_live_item(item):
    path = getattr(item, "path", None)
    return path is not None and _HERE in path.parents


def _gated(item):
    return _is_live_item(item) and item.path.name != REDACTION_MODULE


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "live: reaches a real workspace or tenant; gated on TEAMUP_LIVE=1",
    )


def pytest_collection_modifyitems(config, items):
    state = _state()
    enabled = os.environ.get(LIVE_VARIABLE) == "1"
    for item in items:
        if not _is_live_item(item):
            continue
        state.node_ids.append(item.nodeid)
        state.known.add(item.nodeid)
        state.outcomes.setdefault(item.nodeid, "not run")
        if item.path.name == REDACTION_MODULE:
            continue
        if not enabled:
            item.add_marker(pytest.mark.skip(reason=NOT_RUN_REASON))


def _reason(report):
    longrepr = report.longrepr
    if isinstance(longrepr, tuple) and len(longrepr) == 3:
        return str(longrepr[2]).removeprefix("Skipped: ")
    return ""


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_logreport(report):
    state = _state()
    if report.nodeid not in state.known:
        return
    # A failing assertion of this directory must never print a credential.
    scrub_report(report)
    if report.skipped:
        state.outcomes[report.nodeid] = "skipped"
        state.reasons[report.nodeid] = _reason(report)
    elif report.failed:
        state.outcomes[report.nodeid] = "failed" if report.when == "call" else "error"
    elif report.passed and report.when == "call":
        state.outcomes[report.nodeid] = "passed"


def _counts(results):
    """Pass, fail and skip counts, with the skips broken down by state."""
    counts = {"passed": 0, "failed": 0, "error": 0, "skipped": 0, "not run": 0, "gap": 0}
    for result in results:
        state = result["state"]
        if state in counts:
            counts[state] += 1
        if state in ("skipped", "not run", "gap"):
            counts["skipped"] += 1
    return counts


def _results(state):
    results = []
    for nodeid in state.node_ids:
        outcome = state.outcomes.get(nodeid, "not run")
        reason = state.reasons.get(nodeid, "")
        if outcome == "skipped" and reason == NOT_RUN_REASON:
            state_name = "not run"
        elif outcome == "skipped" and reason.startswith("live gap"):
            state_name = "gap"
        else:
            state_name = outcome
        results.append(
            {
                "node": nodeid,
                "state": state_name,
                "reason": reason,
                "identity_mode": state.identity,
                "identity_model": identity_label(state.identity),
            }
        )
    return results


def pytest_sessionfinish(session, exitstatus):
    state = _state()
    if not state.node_ids:
        return
    results = _results(state)
    record = machine_record(
        state,
        finished=utc_stamp(),
        counts=_counts(results),
        results=results,
    )
    try:
        EvidenceWriter(evidence_directory()).write(record)
    except Exception as error:  # noqa: BLE001 - evidence never fails a run
        live_logger().warning("live evidence was not written: %s", error)
    finally:
        # The run is over: the credential values leave the process with it.
        REDACTOR.clear()


@pytest.fixture(scope="session")
def live_state():
    """What this machine's live run observed."""
    return _state()


@pytest.fixture(scope="session")
def live_session(live_state):
    """The live entry point, or a skip when the run is not enabled or not configured.

    Pacing is enforced at the provider boundary, not by this fixture.
    """
    if os.environ.get(LIVE_VARIABLE) != "1":
        pytest.skip(NOT_RUN_REASON)
    try:
        live_state.configure(configuration(), identity_mode())
    except LiveError as error:
        pytest.skip(f"live not configured: {error}")
    session = LiveSession(live_state)
    with instrumented(live_state.recorder):
        yield session


@pytest.fixture(autouse=True)
def _redacted_logging():
    """Every record of this directory's tests is redacted before any handler.

    The scope is this directory on purpose: a process-wide record factory
    would also rewrite the logs of every other suite in the same run.
    """
    with redacted_logging():
        yield


@pytest.fixture(autouse=True)
def _stopped_run(request, live_state):
    """A stopped run never continues: the first rate limit ends it."""
    if live_state.recorder.stop is not None and _gated(request.node):
        pytest.skip(f"live run stopped at the first rate limit: {live_state.recorder.stop}")
