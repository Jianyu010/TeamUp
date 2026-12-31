"""The split of ``3 · Linux ST`` into ``3 · Linux ST`` and the worker jobs (#992, #1045).

The worker jobs run exactly ``tests/integration/test_worker_*.py``; the system job runs
everything else it ran before. Since #1045 several worker jobs share those files: fixed ones
name their files, the last one takes what the shell's GLOBIGNORE leaves of the glob. Every job
writes its own outcomes file, every worker job is a required check, and the comparisons that
read outcomes must read every file. Each check here is derived from the workflow's own
commands, so a file that runs twice, a file that runs nowhere, or a job that is not required
fails on the workflow text.
"""

from __future__ import annotations

import fnmatch
import json
import re
from pathlib import Path

import pytest
from test_linux_coverage import _jobs

from scripts.ci import labels

ROOT = Path(__file__).resolve().parents[3]
SYSTEM = "linux-st"
WORKERS_GLOB = "tests/integration/test_worker_*.py"
ROOTS = ("tests/integration", "tests/plugin/mcp")
# Worker files that do not exist yet, or that a later task adds.
NEW = {
    "tests/integration/test_worker_new.py",
    "tests/integration/test_worker_early_mentions.py",
    "tests/integration/test_worker_background.py",
    # Names like the ones a fixed part takes.
    "tests/integration/test_worker_approval_new.py",
    "tests/integration/test_worker_notice_recovery_new.py",
    "tests/integration/test_worker_sharing_new.py",
}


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


def shell_ignored(job: str) -> list[str]:
    """The patterns a job's GLOBIGNORE removes from a glob before pytest sees it."""
    found = re.findall(r"(?m)^\s*GLOBIGNORE=(\S+)\s*$", job)
    assert len(found) <= 1
    return [pattern for value in found for pattern in value.strip("'\"").split(":") if pattern]


def covers(command: str, file: str, ignored: tuple[str, ...] = ()) -> bool:
    """Whether a pytest command runs ``file``: under one of its paths or globs, not excluded by
    one of its ``--ignore-glob`` options, and not removed by the shell before pytest starts."""
    tokens = command.split()
    ignore = [token.split("=", 1)[1].strip("'\"") for token in tokens if token.startswith("--ignore-glob=")]
    if any(fnmatch.fnmatch(file, pattern) for pattern in ignore):
        return False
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


def is_worker(file: str) -> bool:
    return fnmatch.fnmatch(file, WORKERS_GLOB)


def worker_jobs(jobs_: dict[str, str]) -> list[str]:
    """The Linux jobs that run worker files: every job but the system job whose command
    covers one of them."""
    return sorted(
        name for name, job in jobs_.items()
        if name.startswith("linux-st") and name != SYSTEM
        and any(covers(pytest_command(job), file, tuple(shell_ignored(job)))
                for file in test_files() if is_worker(file))
    )


def test_every_system_test_file_runs_in_exactly_one_job():
    jobs_ = jobs()
    workers = worker_jobs(jobs_)
    assert len(workers) >= 2, workers
    system = pytest_command(jobs_[SYSTEM])
    commands = {SYSTEM: (system, ())} | {
        name: (pytest_command(jobs_[name]), tuple(shell_ignored(jobs_[name]))) for name in workers
    }
    for root in ROOTS:
        assert root in system.split()
    missing, twice = [], []
    for file in sorted(set(test_files()) | NEW):
        ran = [name for name, (command, ignored) in commands.items() if covers(command, file, ignored)]
        if not ran:
            missing.append(file)
        elif len(ran) > 1:
            twice.append(file)
        else:
            assert (ran == [SYSTEM]) is (not is_worker(file)), file
    assert not missing, f"in no job: {missing}"
    assert not twice, f"in both jobs: {twice}"


def test_every_worker_job_is_a_required_check_with_its_label_and_the_gate_waits_for_it():
    policy = json.loads((ROOT / ".github/ci/policy.json").read_text(encoding="utf-8"))
    checks = policy["required_checks"]
    jobs_ = jobs()
    workers = worker_jobs(jobs_)
    assert len(workers) >= 2, workers
    (needs,) = re.findall(r"\n    needs: \[(.+)\]\n", jobs_["windows-coverage"])
    text = (ROOT / "scripts/ci/labels.py").read_text(encoding="utf-8")
    for name in workers:
        label = re.search(r"^    name: (.+)$", jobs_[name], re.MULTILINE)[1].strip()
        assert label in checks, label
        assert label in labels.GATE_LABELS, label
        assert f'"{label}": "{labels.GATE_LABELS[label]}"' in text
        assert name in needs.split(", ")


def test_every_job_writes_its_own_outcomes_file():
    jobs_ = jobs()
    workers = worker_jobs(jobs_)
    assert len(workers) >= 2, workers
    for name in [SYSTEM, *workers]:
        job = jobs_[name]
        assert f"--outcomes-file=results/{name}.jsonl" in job, name
        assert f"name: outcomes-{name}\n          path: results/*.jsonl\n" in job, name
        assert "if-no-files-found: error" in job, name


def test_the_comparisons_read_the_outcomes_of_every_job():
    """The Windows-covers-Linux comparison names every Linux outcomes file the jobs write,
    so a job whose outcomes are missing from it fails here."""
    jobs_ = jobs()
    workers = worker_jobs(jobs_)
    # Every Linux system job's outcomes are compared; contract and install have no twin.
    system_written = {f"outcomes-{name}" for name in (SYSTEM, *workers, "linux-st-console", "linux-st-cross")}
    gate = jobs_["windows-coverage"]
    linux_list = gate.split("--linux ", 1)[1].split("--windows", 1)[0]  # the folded command
    listed = set(re.findall(r"outcomes/(outcomes-\S+?)/", linux_list))
    assert system_written <= listed, sorted(system_written - listed)
    assert {f"outcomes-{name}" for name in workers} <= listed
    # The unrun comparison is test_unrun_tests.py's own: it reads the runs of the jobs it
    # names, and that test names every worker job (see its system side).


@pytest.mark.parametrize("breakage", ["no_job", "left_out", "twice"])
def test_the_split_checks_fail_when_the_workflow_is_broken(breakage, monkeypatch):
    """The same checks on a broken workflow: the worker jobs missing, the worker files left
    out of every job, or running in the system job as well. Each must fail."""
    real = jobs()

    def broken():
        copy = dict(real)
        workers = worker_jobs(real)
        if breakage == "no_job":
            for name in workers:
                del copy[name]
        elif breakage == "left_out":
            for name in workers:
                copy[name] = copy[name].replace("tests/integration/test_worker_", "tests/integration/test_nothing_")
        else:
            copy[SYSTEM] = re.sub(r"--ignore-glob='tests/integration/test_worker_[^']*'\s*", "", copy[SYSTEM])
        return copy

    monkeypatch.setitem(globals(), "jobs", broken)
    with pytest.raises(AssertionError):
        test_every_system_test_file_runs_in_exactly_one_job()
    if breakage == "no_job":
        with pytest.raises((AssertionError, KeyError)):
            test_every_job_writes_its_own_outcomes_file()
        with pytest.raises((AssertionError, KeyError)):
            test_every_worker_job_is_a_required_check_with_its_label_and_the_gate_waits_for_it()
        # The comparisons test reads the gate's own text, which a deleted job does not change.
