"""The split of ``3 · Linux ST`` into ``3 · Linux ST`` and ``3 · Linux ST · Workers`` (#992).

The workers job runs exactly ``tests/integration/test_worker_*.py``; the system job runs
everything else it ran before. Both write their own outcomes file, the new job is a required
check, and the comparisons that read outcomes must read the new file too. Each check here is
derived from the workflow's own commands, so a file that runs twice, a file that runs
nowhere, or a job that is not required fails on the workflow text.
"""

from __future__ import annotations

import fnmatch
import json
import re
from pathlib import Path

import pytest
from test_linux_coverage import _jobs

ROOT = Path(__file__).resolve().parents[3]
WORKERS, SYSTEM = "linux-st-workers", "linux-st"
WORKERS_LABEL = "3 · Linux ST · Workers"
WORKERS_GLOB = "tests/integration/test_worker_*.py"
ROOTS = ("tests/integration", "tests/plugin/mcp")


def jobs() -> dict[str, str]:
    """The workflow's jobs, by name."""
    return _jobs()


def pytest_command(job: str) -> str:
    """The pytest invocation of a job, with its line continuations joined."""
    steps = re.findall(r"(?m)^      - name: .*\n(?:        .*\n?)+", job)
    commands = [step for step in steps if "pytest" in step]
    assert len(commands) == 1, [step.splitlines()[0] for step in commands]
    lines = [line.strip().rstrip("\\") for line in commands[0].splitlines()[1:]]
    lines[0] = re.sub(r"^run: >-\s*", "", lines[0])
    return " ".join(lines)


def covers(command: str, file: str) -> bool:
    """Whether a pytest command runs ``file``: under one of its paths or globs, and not
    excluded by one of its ``--ignore-glob`` options."""
    tokens = command.split()
    ignored = [token.split("=", 1)[1].strip("'\"") for token in tokens if token.startswith("--ignore-glob=")]
    if any(fnmatch.fnmatch(file, pattern) for pattern in ignored):
        return False
    named = [token for token in tokens if token.startswith("tests/") and not token.startswith("--")]
    return any(fnmatch.fnmatch(file, token) or file.startswith(token.rstrip("/") + "/") for token in named)


def test_files() -> list[str]:
    files = sorted(
        path.relative_to(ROOT).as_posix()
        for root in ROOTS for path in (ROOT / root).rglob("test_*.py")
    )
    assert files, ROOTS
    return files


def test_every_system_test_file_runs_in_exactly_one_of_the_two_jobs():
    jobs_ = jobs()
    assert WORKERS in jobs_, "the workers job is missing from the workflow"
    workers, system = pytest_command(jobs_[WORKERS]), pytest_command(jobs_[SYSTEM])
    assert WORKERS_GLOB in workers.split() and "--ignore-glob" not in workers
    assert f"--ignore-glob='{WORKERS_GLOB}'" in system
    for root in ROOTS:
        assert root in system.split()
    missing, twice = [], []
    for file in test_files():
        ran = [name for name, command in ((WORKERS, workers), (SYSTEM, system)) if covers(command, file)]
        if not ran:
            missing.append(file)
        elif len(ran) > 1:
            twice.append(file)
        else:
            assert ran == [WORKERS if fnmatch.fnmatch(file, WORKERS_GLOB) else SYSTEM], file
    assert not missing, f"in no job: {missing}"
    assert not twice, f"in both jobs: {twice}"


def test_the_workers_job_is_a_required_check_with_its_label_and_the_gate_waits_for_it():
    policy = json.loads((ROOT / ".github/ci/policy.json").read_text(encoding="utf-8"))
    checks = policy["required_checks"]
    assert WORKERS_LABEL in checks, WORKERS_LABEL
    jobs_ = jobs()
    assert f"    name: {WORKERS_LABEL}\n" in jobs_[WORKERS]
    (needs,) = re.findall(r"\n    needs: \[(.+)\]\n", jobs_["windows-coverage"])
    assert WORKERS in needs.split(", ")
    labels = (ROOT / "scripts/ci/labels.py").read_text(encoding="utf-8")
    assert f'"{WORKERS_LABEL}": "gate/linux-st-workers-failed"' in labels


def test_both_jobs_write_their_own_outcomes_file():
    jobs_ = jobs()
    for name in (WORKERS, SYSTEM):
        job = jobs_[name]
        assert f"--outcomes-file=results/{name}.jsonl" in job, name
        assert f"name: outcomes-{name}\n          path: results/*.jsonl\n" in job, name
        assert "if-no-files-found: error" in job, name


def test_the_comparisons_read_the_outcomes_of_both_jobs():
    """The Windows-covers-Linux comparison names every Linux outcomes file the jobs write,
    so a job whose outcomes are missing from it fails here."""
    jobs_ = jobs()
    # Every Linux system job's outcomes are compared; contract and install have no twin.
    system_written = {f"outcomes-{name}" for name in (SYSTEM, WORKERS, "linux-st-console", "linux-st-cross")}
    gate = jobs_["windows-coverage"]
    linux_list = gate.split("--linux ", 1)[1].split("--windows", 1)[0]  # the folded command
    listed = set(re.findall(r"outcomes/(outcomes-\S+?)/", linux_list))
    assert system_written <= listed, sorted(system_written - listed)
    assert "outcomes-linux-st-workers" in listed
    # The unrun comparison is test_unrun_tests.py's own: it reads the runs of the jobs it
    # names, and that test names both jobs (see its system side).


@pytest.mark.parametrize("breakage", ["no_job", "left_out", "twice"])
def test_the_split_checks_fail_when_the_workflow_is_broken(breakage, monkeypatch):
    """The same checks on a broken workflow: the workers job missing, the workers files
    left out of both jobs, or running in both. Each must fail."""
    real = jobs()

    def broken():
        copy = dict(real)
        if breakage == "no_job":
            del copy[WORKERS]
        elif breakage == "left_out":
            copy[WORKERS] = copy[WORKERS].replace(WORKERS_GLOB, "tests/integration/test_nothing_*.py")
        else:
            copy[SYSTEM] = copy[SYSTEM].replace(f"--ignore-glob='{WORKERS_GLOB}'", "")
        return copy

    monkeypatch.setitem(globals(), "jobs", broken)
    with pytest.raises(AssertionError):
        test_every_system_test_file_runs_in_exactly_one_of_the_two_jobs()
    if breakage == "no_job":
        with pytest.raises((AssertionError, KeyError)):
            test_both_jobs_write_their_own_outcomes_file()
        with pytest.raises((AssertionError, KeyError)):
            test_the_workers_job_is_a_required_check_with_its_label_and_the_gate_waits_for_it()
        # The comparisons test reads the gate's own text, which a deleted job does not change.
