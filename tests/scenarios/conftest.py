"""Collect scenario suites only when TEAMUP_SCENARIOS names them.

The PR gate runs plain ``pytest`` without the variable, so every suite
directory is ignored and no scenario is collected. Nightly sets
``TEAMUP_SCENARIOS=nightly``. See docs/ci/contract.md.
"""

import os
import sys
import threading
import time
import traceback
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

#: How long a scenario runs before the stacks of all threads are written, and how often
#: after that.
STACKS_AFTER_SECONDS = 300
_progress_log = None


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "scenario(id, title, last=False): catalogue ID and title for the results file; "
        "``last`` runs it after all others, so that a stall there hides no other scenario",
    )


def _id_list(name):
    return {
        value.strip() for value in os.environ.get(name, "").split(",") if value.strip()
    }


def _runs_last(item):
    mark = item.get_closest_marker("scenario")
    return mark is not None and bool(mark.kwargs.get("last"))


def pytest_collection_modifyitems(config, items):
    """Apply the ID lists a workflow passed in, before pytest_collection_finish records them.

    ``TEAMUP_SCENARIO_EXCLUDE`` drops the listed scenarios; ``TEAMUP_SCENARIO_ONLY``
    keeps only them, which the informational run of the excluded set uses. A run
    that sets neither — local, Linux or macOS — drops nothing. Setting both is an
    error, as it is for the benchmarks. Drops are reported
    as deselections and printed.
    """
    items.sort(key=_runs_last)  # stable: the others keep their order
    excluded = _id_list("TEAMUP_SCENARIO_EXCLUDE")
    only = _id_list("TEAMUP_SCENARIO_ONLY")
    if not excluded and not only:
        return
    if excluded and only:
        raise pytest.UsageError(
            "TEAMUP_SCENARIO_ONLY and TEAMUP_SCENARIO_EXCLUDE conflict"
        )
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


def _note(text):
    """Add a line to ``progress.log`` in the results directory.

    The operating system has the line at once, so it outlives a killed step, whose
    output does not: the workflow pipes it through ``tail``.
    """
    global _progress_log
    if _progress_log is None:
        import _results

        path = _results.results_dir() / "progress.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        _progress_log = path.open("w", encoding="utf-8", buffering=1)
    _progress_log.write(f"{time.strftime('%H:%M:%S', time.gmtime())} {text}\n")


def _stacks():
    """Where every other thread is. It returns text only: a kept frame keeps files open."""
    names = {thread.ident: thread.name for thread in threading.enumerate()}
    lines = []
    for ident, frame in sys._current_frames().items():
        if ident != threading.get_ident():
            lines.append(f"Thread {names.get(ident, ident)} (most recent call first):")
            lines += [
                f'  File "{at.f_code.co_filename}", line {line} in {at.f_code.co_name}'
                for at, line in traceback.walk_stack(frame)
            ]
    return "\n".join(lines)


def _log_stacks(id_, ended):
    """Log the stacks each ``STACKS_AFTER_SECONDS`` until ``ended``.

    Not ``faulthandler.dump_traceback_later``: it reads the frames of running threads
    without the GIL, which can crash or hang a healthy process. This thread needs the GIL,
    so a scenario that hangs while it holds the GIL leaves no stacks.
    """
    while not ended.wait(STACKS_AFTER_SECONDS):
        _note(f"{id_} is still running\n{_stacks()}")


@pytest.hookimpl(wrapper=True)
def pytest_runtest_protocol(item):
    """Log each scenario, and where all threads of this process are when it runs for long.

    It only writes: it ends, fails and retries nothing.
    """
    mark = item.get_closest_marker("scenario")
    if mark is None:
        return (yield)
    _note(f"{mark.args[0]} started")
    started, ended = time.monotonic(), threading.Event()
    watch = threading.Thread(
        target=_log_stacks, args=(mark.args[0], ended), name="scenario-stacks", daemon=True
    )
    watch.start()
    try:
        return (yield)
    finally:
        ended.set()
        watch.join()
        _note(f"{mark.args[0]} ended after {time.monotonic() - started:.0f} s")


@pytest.fixture
def progress(request):
    """Log how far a long scenario is: steady lines mean slow, none mean stalled."""
    id_, started = request.node.get_closest_marker("scenario").args[0], time.monotonic()
    return lambda text: _note(f"{id_} {text} after {time.monotonic() - started:.0f} s")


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
