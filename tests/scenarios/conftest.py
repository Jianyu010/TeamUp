"""Collect scenario suites only when TEAMUP_SCENARIOS names them.

The PR gate runs plain ``pytest`` without the variable, so every suite
directory is ignored and no scenario is collected. Nightly sets
``TEAMUP_SCENARIOS=nightly``. See docs/ci/contract.md.
"""

import os
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
_SUITES = ("nightly", "nightly_macos", "nightly_linux_updates", "perf", "weekly")
_ENABLED = {
    name.strip()
    for name in os.environ.get("TEAMUP_SCENARIOS", "").split(",")
    if name.strip()
}
collect_ignore_glob = [f"{suite}/*" for suite in _SUITES if suite not in _ENABLED]

# The suites import _stack and _results as top-level modules.
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

_records = {}
_finished_tests = set()
_session_start = None


def pytest_configure(config):
    config.addinivalue_line(
        "markers", "scenario(id, title): catalogue ID and title for the results file"
    )


def _id_list(name):
    return {
        value.strip() for value in os.environ.get(name, "").split(",") if value.strip()
    }


def _record_dropped(ids):
    """Append the dropped IDs so the job can check them against the policy."""
    path = os.environ.get("TEAMUP_SCENARIO_DROPPED_FILE")
    if not path or not ids:
        return
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("a", encoding="utf-8") as handle:
        for id_ in sorted(set(ids)):
            handle.write(f"{id_}\n")


def pytest_collection_modifyitems(config, items):
    """Apply the ID lists a workflow passed in, before pytest_collection_finish records them.

    ``TEAMUP_SCENARIO_EXCLUDE`` drops the listed scenarios; ``TEAMUP_SCENARIO_ONLY``
    keeps only them, which the informational run of the excluded set uses. A run
    that sets neither — local, Linux or macOS — drops nothing, and a non-Windows CI
    run that sets the exclusion list fails here instead of losing a scenario.
    """
    excluded = _id_list("TEAMUP_SCENARIO_EXCLUDE")
    only = _id_list("TEAMUP_SCENARIO_ONLY")
    if excluded and sys.platform != "win32" and os.environ.get("CI"):
        raise pytest.UsageError(
            "TEAMUP_SCENARIO_EXCLUDE is a Windows-lane variable; only the Windows job may set it"
        )
    if not excluded and not only:
        return
    kept, removed, dropped, selected = [], [], [], []
    for item in items:
        mark = item.get_closest_marker("scenario")
        id_ = str(mark.args[0]) if mark is not None and len(mark.args) >= 2 else None
        if id_ is not None and id_ in excluded:
            dropped.append(id_)
            removed.append(item)
            continue
        if only and (id_ is None or id_ not in only):
            removed.append(item)
            continue
        kept.append(item)
        if only and id_ is not None:
            selected.append(id_)
    if removed:
        config.hook.pytest_deselected(items=removed)
    if dropped:
        print(f"dropped by TEAMUP_SCENARIO_EXCLUDE: {', '.join(sorted(set(dropped)))}")
        _record_dropped(dropped)
    if only:
        print(f"kept by TEAMUP_SCENARIO_ONLY: {', '.join(sorted(set(selected)))}")
    items[:] = kept


def pytest_sessionstart(session):
    global _session_start
    import _results

    _session_start = _results.utc_now()


def pytest_collection_finish(session):
    for item in session.items:
        mark = item.get_closest_marker("scenario")
        if mark is None or len(mark.args) < 2:
            continue
        _records[item.nodeid] = {
            "id": mark.args[0],
            "title": mark.args[1],
            "suite": item.path.parent.name,
            "status": "pass",
            "detail": "",
            "duration_s": 0.0,
        }
    write_results()


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item, call):
    report = yield
    setattr(item, f"rep_{report.when}", report)
    mark = item.get_closest_marker("scenario")
    if mark is None or len(mark.args) < 2:
        return report
    record = _records[item.nodeid]
    record["duration_s"] += report.duration
    for key, value in report.user_properties:
        if key == "detail" and record["status"] == "pass":
            record["detail"] = str(value)
    # Keep the most severe outcome across setup, call and teardown.
    if report.skipped:
        if hasattr(report, "wasxfail"):
            record.update(
                status="skip", detail=f"known issue (xfail): {report.wasxfail}"
            )
        elif record["status"] == "pass":
            reason = report.longrepr[2] if isinstance(report.longrepr, tuple) else ""
            record.update(status="skip", detail=str(reason))
    elif report.failed:
        if record["status"] != "fail":
            record.update(
                status="fail" if report.when == "call" else "error",
                detail=report.longreprtext[-1800:],
            )
    elif report.passed and report.when == "call" and hasattr(report, "wasxfail"):
        record.update(status="fail", detail="xfail(strict) test unexpectedly passed")
    if report.when == "teardown":
        _finished_tests.add(item.nodeid)
        write_results()
    return report


def write_results():
    if not _records:
        return
    import _results

    suites = {}
    for node_id, record in _records.items():
        finished = node_id in _finished_tests
        suites.setdefault(record["suite"], []).append(
            _results.scenario_entry(
                record["id"],
                record["title"],
                record["status"] if finished else "error",
                record["duration_s"],
                record["detail"] if finished else "scenario did not finish",
            )
        )
    for suite, entries in suites.items():
        entries.sort(key=lambda entry: entry["id"])
        doc = _results.document(suite, _session_start, entries, [])
        _results.write(_results.results_dir() / suite / "scenarios.json", doc)


@pytest.fixture
def ws(request):
    """A short /tmp workspace; its processes are always stopped, logs shown on failure."""
    from _stack import Workspace

    workspace = Workspace()
    yield workspace
    call = getattr(request.node, "rep_call", None)
    if call is not None and call.failed:
        sys.stderr.write(workspace.logs())
    workspace.close()


@pytest.fixture(scope="session")
def workspace_venv():
    """Bin directory of one venv with all three packages installed from local paths."""
    import shutil

    from _stack import CLIENT_PACKAGE, install_venv, scenario_temp_dir

    root = scenario_temp_dir("tu-venv-")
    try:
        yield install_venv(root / "all", ["server", CLIENT_PACKAGE, "plugin/mcp"])
    finally:
        shutil.rmtree(root, ignore_errors=True)
