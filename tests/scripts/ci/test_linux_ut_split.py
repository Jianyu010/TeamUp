"""The split of the long step of ``3 · Linux UT`` into two jobs (#1089).

``3 · Linux UT · Operations`` runs exactly ``tests/scripts/ops``, and ``3 · Linux UT`` runs
``tests/scripts`` without that directory, so every file of the step runs in exactly one job
and a new file lands in a job. The file check in ``test_linux_coverage.py`` covers both jobs;
the checks here add the scope of the new job, the names its path and the exclusion use, and
the proof that a broken split fails. Each is derived from the workflow's own commands, so a
file that runs twice, a file that runs nowhere, or a path that does not exist fails here.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import test_linux_coverage as unit_tests

from scripts.ci import unrun_tests

ROOT = Path(__file__).resolve().parents[3]
OPERATIONS = "linux-ut-operations"
REST = "linux-ut"
PATH = "tests/scripts/ops"
EXCLUSION = "--ignore-glob='tests/scripts/ops/*'"
# Files that do not exist yet, or that a later task adds.
NEW = {
    "tests/scripts/ops/test_new.py",
    "tests/scripts/ops/new/test_new.py",
    "tests/scripts/ops/server_update/test_new.py",
    "tests/scripts/ops/server_update/new/test_new.py",
}
# Names like the operations directory that the exclusion must not take.
ELSEWHERE = (
    "tests/scripts/test_new.py",
    "tests/scripts/new/test_new.py",
    "tests/scripts/ci/test_new.py",
    "tests/scripts/ci/new/test_new.py",
    "tests/scripts/ops_test.py",
    "tests/scripts/operations/test_new.py",
)


def jobs() -> dict[str, str]:
    """The workflow's jobs, by name."""
    return unit_tests._jobs()


def _without_exclusion(job: str) -> str:
    """The job's text without the line that carries the exclusion; a blank line would end the
    folded command, and the check would then read no run at all."""
    return re.sub(rf"(?m)^[ ]*{re.escape(EXCLUSION)}\n", "", job)


def operations_files() -> set[str]:
    files = {
        path.relative_to(ROOT).as_posix()
        for pattern in unrun_tests.PATTERNS[unrun_tests.PYTHON]
        for path in (ROOT / PATH).rglob(pattern)
    }
    assert files, PATH
    return files | NEW


def test_the_operations_job_runs_exactly_the_operations_tests():
    """The server update tests took most of the step whose job was cancelled at its limit
    (#1089). Every split that runs each file once passes the file check, also one that leaves
    them in ``3 · Linux UT``."""
    own, rest = unit_tests._pytest_run(OPERATIONS), unit_tests._pytest_run(REST)
    files = operations_files()
    assert {file for file in files if own.covers(file)} == files
    assert not [file for file in files if rest.covers(file)]
    # The exclusion takes that directory only: every other name under tests/scripts stays.
    for file in ELSEWHERE:
        assert rest.covers(file) and not own.covers(file), file


def test_every_path_and_exclusion_of_the_unit_jobs_names_an_existing_file():
    """A typing error made in the new job or in the exclusion leaves the real files in one job,
    so the check that every file runs once stays green while a job asks pytest for a path that
    does not exist."""
    for name in unit_tests.UNIT:
        run = unit_tests._pytest_run(name)
        assert run.paths, name
        for pattern in [*run.paths, *(value for _, value in run.ignored)]:
            assert list(ROOT.glob(pattern)), f"{name}: nothing is named {pattern}"


@pytest.mark.parametrize("breakage", [
    "no_job", "in_both", "in_none", "typing_error_in_the_exclusion", "typing_error_in_both",
])
def test_the_split_checks_fail_when_the_workflow_is_broken(breakage, monkeypatch):
    """The same checks on a broken workflow: the new job missing, the operations tests in both
    jobs, in neither, or named with a typing error in one place or in both."""
    broken = dict(jobs())
    assert PATH in broken[OPERATIONS] and EXCLUSION in broken[REST]
    wrong_path, wrong_exclusion = "tests/scripts/operation", "--ignore-glob='tests/scripts/operation/*'"
    if breakage == "no_job":
        del broken[OPERATIONS]
        broken[REST] = _without_exclusion(broken[REST])
    elif breakage == "in_both":
        broken[REST] = _without_exclusion(broken[REST])
    elif breakage == "in_none":
        broken[OPERATIONS] = broken[OPERATIONS].replace(PATH, wrong_path)
    elif breakage == "typing_error_in_the_exclusion":
        broken[REST] = broken[REST].replace(EXCLUSION, wrong_exclusion)
    else:
        broken[OPERATIONS] = broken[OPERATIONS].replace(PATH, wrong_path)
        broken[REST] = broken[REST].replace(EXCLUSION, wrong_exclusion)
    monkeypatch.setattr(unit_tests, "_jobs", lambda: broken)

    def once() -> None:
        unit_tests.test_every_unit_test_file_is_in_exactly_one_unit_job()

    if breakage == "no_job":
        # The file check names the job, the scope check finds none, and the coverage job would
        # not wait for the part the new job measures.
        with pytest.raises(KeyError):
            once()
        with pytest.raises(KeyError):
            test_the_operations_job_runs_exactly_the_operations_tests()
        with pytest.raises(AssertionError):
            unit_tests.test_the_coverage_job_waits_for_every_job_that_measures_coverage()
    elif breakage == "in_both":
        with pytest.raises(AssertionError, match="tests/scripts/ops/"):
            once()
    elif breakage in ("in_none", "typing_error_in_the_exclusion"):
        with pytest.raises(AssertionError, match="tests/scripts/ops/"):
            once()
        with pytest.raises(AssertionError, match="nothing is named"):
            test_every_path_and_exclusion_of_the_unit_jobs_names_an_existing_file()
    else:
        # The same wrong name in both places still leaves every file one job, the remainder.
        once()
        with pytest.raises(AssertionError, match="nothing is named"):
            test_every_path_and_exclusion_of_the_unit_jobs_names_an_existing_file()
        with pytest.raises(AssertionError):
            test_the_operations_job_runs_exactly_the_operations_tests()
