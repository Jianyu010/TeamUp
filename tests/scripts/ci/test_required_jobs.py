"""The checks that collect the results of the test jobs require every one of them (#1102, F18).

When a test job is split, its new part has to be in the ``needs`` of the collecting check, and the
script of that check has to require it. Both are read from the workflow here, so a part that is
missing in either place is found without naming it in a test.
"""

from __future__ import annotations

import json
import re
import textwrap

import pytest
from test_system_jobs import _conclusion, _jobs, _needs

COLLECTORS = ("windows-coverage", "system-test-results")


def _ends_red(collector: str, results: dict[str, str], monkeypatch) -> bool:
    """Run the script that looks at the results, in this process: it is asked more than a hundred times."""
    (step,) = [step for step in _jobs()[collector].split("\n      - ") if "toJSON(needs)" in step]
    assert "shell: python" in step
    script = re.split(r"\n(?= {0,8}\S)", step.split("run: |\n", 1)[1])[0]
    needs = {name: {"result": result, "outputs": {}} for name, result in results.items()}
    monkeypatch.setenv("NEEDS", json.dumps(needs))
    try:
        exec(compile(textwrap.dedent(script), collector, "exec"), {"__name__": "__main__"})  # noqa: S102 - our own workflow
    except SystemExit as ended:
        return ended.code not in (None, 0)
    return False


def _without_a_pass(collector: str, name: str, result: str | None) -> dict[str, str]:
    results = dict.fromkeys(_needs(_jobs()[collector]), "success")
    if result is None:
        del results[name]
    else:
        results[name] = result
    return results


@pytest.mark.parametrize("collector", COLLECTORS)
def test_a_check_is_green_when_every_job_it_needs_passed(collector, monkeypatch):
    results = dict.fromkeys(_needs(_jobs()[collector]), "success")
    assert len(results) > 5
    assert not _ends_red(collector, results, monkeypatch)
    assert _conclusion(collector, "pull_request", False, results) == "success"


# GitHub always names every needed job, so only a check with a list of its own can find one missing.
@pytest.mark.parametrize(("collector", "result"), [
    *((collector, result) for collector in COLLECTORS for result in ("failure", "cancelled", "skipped")),
    ("system-test-results", None),
])
def test_a_check_requires_every_job_it_needs(collector, result, monkeypatch):
    forgotten = [
        name for name in _needs(_jobs()[collector])
        if not _ends_red(collector, _without_a_pass(collector, name, result), monkeypatch)
    ]
    assert forgotten == [], f"{collector} needs these jobs, but its script does not require them"


def test_windows_coverage_needs_every_job_that_records_test_outcomes():
    jobs = _jobs()
    recording = {name for name, job in jobs.items() if "--outcomes-file=" in job}
    assert len(recording) > 20
    assert recording - set(_needs(jobs["windows-coverage"])) == set()
