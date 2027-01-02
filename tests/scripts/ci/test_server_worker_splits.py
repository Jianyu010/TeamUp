"""The split of the Server unit tests and of the Linux system tests (#1045, #1052, task 332).

docs/ci/README.md, "Windows test runs", and docs/ci/contract.md, "Pull request Windows coverage".
What a job runs is read from its command, so a new test file has to be in exactly one part,
whichever part that is. The Linux remainder job leaves fixed files to its neighbours with the
shell's GLOBIGNORE; the model of that, in test_linux_st_workers_split.py, is checked against
the real shell below.
"""

from __future__ import annotations

import fnmatch
import os
import re
import shlex
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from test_labels import _job_names
from test_linux_st_workers_split import (
    CHATS,
    IDENTITY,
    MESSAGES_JOINING,
    ROOTS,
    SYSTEM,
    covers,
    is_worker,
    pytest_command,
    shell_ignored,
    split_jobs,
    worker_jobs,
)
from test_linux_st_workers_split import (
    test_files as existing_files,
)
from test_system_jobs import (
    ROOT,
    _conclusion,
    _expanded,
    _jobs,
    _key,
    _needs,
    _problems,
    _starts,
)

from scripts.ci import gate, labels, unrun_tests, windows_pytest
from tests._env import PROCESS_START_TIMEOUT, allow, minimal_env

SERVER = "tests/server"
# What the one Server job ran before the split, as its command named it.
FORMER_IGNORE = "*test_member_*.py"

# Server files that do not exist yet, wherever they are added.
NEW_SERVER = {
    "tests/server/test_new.py",
    "tests/server/new/test_new.py",
    "tests/server/src/teamup_server/test_new.py",
    "tests/server/src/teamup_server/new_test.py",
    # A name like one of a fixed list, and one like the Members prefix.
    "tests/server/src/teamup_server/test_health_check_new.py",
    "tests/server/src/teamup_server/test_member_new.py",
    # The same names in another directory.
    "tests/server/src/teamup_server/nested/test_health_check.py",
    "tests/server/src/teamup_server/nested/test_member_new.py",
    "tests/server/src/teamup_server/test_health_check_new/test_new.py",
}


def _existing(prefix: str) -> set[str]:
    """The Python test files under one directory."""
    return {
        file for file, kind in unrun_tests.test_files(ROOT).items()
        if kind == unrun_tests.PYTHON and file.startswith(f"{prefix}/")
    }


def _runs(platform: str) -> dict[str, list[unrun_tests.Run]]:
    """What each job of a platform passes to pytest."""
    return {
        name: [run for run in unrun_tests.runs(f"  {job.lstrip()}") if run.kind == unrun_tests.PYTHON]
        for name, job in _jobs().items()
        if _key(job, "runs-on").startswith(platform)
    }


def _server_parts() -> dict[str, unrun_tests.Run]:
    """The Windows jobs that run test files of tests/server, with what each one selects."""
    files = _existing(SERVER)
    parts = {}
    for name, runs in _runs("windows").items():
        selected = [run for run in runs if any(map(run.covers, files))]
        if selected:
            (parts[name],) = selected
    return parts


def _all_parts() -> list[str]:
    """Every job of the splits."""
    return sorted({*_server_parts(), *split_jobs(_jobs())})


def _checked_by_coverage() -> list[str]:
    """The parts whose results the coverage job checks itself (docs/ci/contract.md, "Split
    jobs"). For ``linux-st`` and ``linux-st-identity`` the gate alone does it: each is a required check."""
    return [name for name in _all_parts() if name not in (SYSTEM, IDENTITY)]


def _former_server_files() -> set[str]:
    """The Server files the one job ran before the split."""
    return {file for file in _existing(SERVER) if not fnmatch.fnmatchcase(file, FORMER_IGNORE)}


def _excluded(name: str) -> tuple[list[str], list[str]]:
    """The paths and the ignored globs of the step that runs a part's listed exclusions."""
    (command,) = re.findall(r"windows_pytest run-excluded (.+?) 2>&1", _jobs()[name].replace("\\\n", " "))
    words = shlex.split(command)
    assert words[:2] == ["--out", f"results/{name}.excluded.jsonl"]
    return (
        [word for word in words[2:] if not word.startswith("-")],
        [word.removeprefix("--ignore-glob=") for word in words[2:] if word.startswith("-")],
    )


def _expanded_to(paths: list[str], file: str) -> list[str]:
    """What the shell makes of the paths, as far as it leads to ``file``."""
    above = ["/".join(file.split("/")[:end]) for end in range(1, file.count("/") + 2)]
    return [
        found for path in paths for found in above
        if found.count("/") == path.count("/") and fnmatch.fnmatchcase(found, path)
    ]


def _collect(arguments: tuple[str, ...]) -> list[str]:
    """The node IDs pytest itself collects for a command."""
    # A file that this platform cannot import is missing from the whole and the parts alike.
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider",
         "--continue-on-collection-errors", *arguments],
        cwd=ROOT, env=minimal_env(), capture_output=True, text=True, check=False,
        timeout=allow(4 * PROCESS_START_TIMEOUT),
    )
    nodes = [line for line in result.stdout.splitlines() if re.match(r"tests/\S+?\.py::", line)]
    assert nodes, result.stdout[-2000:] + result.stderr[-2000:]
    return nodes


def _shell_expanded(job: str) -> list[str]:
    """The paths a Linux job's command passes to pytest, as the shell expands them."""
    ignored = shell_ignored(job)
    paths = [token for token in pytest_command(job).split()
             if token.startswith("tests/") and not token.startswith("--")]
    # A wildcard stays unquoted, so that the shell expands it as the job's shell does.
    words = " ".join(path if re.fullmatch(r"[\w./*?\[\]-]+", path) else shlex.quote(path) for path in paths)
    script = "shopt -s nullglob; " + (f"GLOBIGNORE={shlex.quote(':'.join(ignored))}; " if ignored else "")
    result = subprocess.run(
        [_bash(), "-c", f"{script}printf '%s\\n' {words}"], cwd=ROOT, env=minimal_env(),
        capture_output=True, text=True, check=False, timeout=allow(PROCESS_START_TIMEOUT),
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.split()


def _bash() -> str:
    """A real bash for the glob of a Linux job.

    ``bash`` on a Windows runner's PATH is the WSL starter, which has no distribution. The
    runner runs its own ``shell: bash`` steps with Git Bash, and that is the one taken here.
    """
    if os.name != "nt":
        return shutil.which("bash") or "/bin/bash"
    git = Path(r"C:\Program Files\Git\bin\bash.exe")
    assert git.is_file(), f"no Git Bash at {git}"
    return str(git)


# ---- the Windows Server unit tests -----------------------------------------------------------


def test_the_server_unit_tests_of_the_former_job_run_in_several_windows_jobs():
    """The split itself: what one job ran is in at least two jobs, and none waits for another."""
    former = sorted(
        name for name, run in _server_parts().items() if any(map(run.covers, _former_server_files()))
    )
    assert len(former) >= 2, former
    for name in former:
        assert not set(_needs(_jobs()[name])) & set(former), f"{name} waits for another part"


def test_every_server_test_file_is_in_exactly_one_windows_job():
    """Also a file that nobody listed: one part takes a fixed list, another takes the rest."""
    parts = _server_parts()
    for file in sorted(_existing(SERVER) | NEW_SERVER):
        found = [name for name, run in parts.items() if run.covers(file)]
        assert len(found) == 1, (file, found)


def test_the_server_jobs_run_nothing_but_server_tests():
    others = {
        file for file, kind in unrun_tests.test_files(ROOT).items()
        if kind == unrun_tests.PYTHON
    } - _existing(SERVER)
    for name, run in _server_parts().items():
        assert [file for file in sorted(others) if run.covers(file)] == [], name


def test_each_server_job_runs_the_listed_exclusions_of_its_own_files():
    for name, run in _server_parts().items():
        paths, ignored = _excluded(name)
        assert (paths, [(True, value) for value in ignored]) == (run.paths, run.ignored), name


def test_a_listed_exclusion_in_any_server_file_runs_in_the_job_that_leaves_it_out():
    """That step reads a glob with other code than pytest does, above all in a subfolder."""
    parts = _server_parts()
    for file in sorted(_existing(SERVER) | NEW_SERVER):
        found = []
        for name in parts:
            paths, ignored = _excluded(name)
            if windows_pytest.under(f"{file}::test_a", _expanded_to(paths, file), ignored):
                found.append(name)
        assert found == [name for name, run in parts.items() if run.covers(file)], file
        assert len(found) == 1, (file, found)


def test_pytest_itself_collects_every_server_test_in_exactly_one_job():
    """The checks above read the command; a hook in a conftest can undo its --ignore-glob."""
    commands = [
        (*(f"--ignore-glob={value}" if is_glob else f"--ignore={value}" for is_glob, value in run.ignored),
         *_expanded(run.paths))
        for run in _server_parts().values()
    ]
    with ThreadPoolExecutor(len(commands) + 1) as pool:
        whole, *parts = pool.map(_collect, [(SERVER,), *commands])
    # Sorted lists, not sets: a test that two jobs run is an error too.
    assert sorted(node for part in parts for node in part) == sorted(whole)


def test_pytest_itself_collects_every_server_test_in_exactly_one_linux_job():
    """The same for the Linux jobs, which test_linux_coverage.py checks by their commands."""
    files = _existing(SERVER)
    commands = []
    for runs in _runs("ubuntu").values():
        for run in runs:
            if any(map(run.covers, files)):
                # Of a job that also runs other folders, only the Server paths count here.
                paths = [path for path in _expanded(run.paths) if path.startswith(SERVER)]
                commands.append((
                    *(f"--ignore-glob={value}" if is_glob else f"--ignore={value}" for is_glob, value in run.ignored),
                    *paths,
                ))
    assert len(commands) >= 3, commands
    with ThreadPoolExecutor(len(commands) + 1) as pool:
        whole, *parts = pool.map(_collect, [(SERVER,), *commands])
    assert sorted(node for part in parts for node in part) == sorted(whole)


# ---- the Linux system and worker tests --------------------------------------------------------


def test_the_system_jobs_do_not_wait_for_each_other():
    for name in (SYSTEM, IDENTITY, CHATS, MESSAGES_JOINING):
        assert not set(_needs(_jobs()[name])) & set(split_jobs(_jobs())), name


def test_the_worker_tests_run_in_several_linux_jobs():
    """Which job runs which worker file is test_linux_st_workers_split.py's own check."""
    workers = worker_jobs(_jobs())
    assert len(workers) >= 2, workers
    for name in workers:
        assert not set(_needs(_jobs()[name])) & set(workers), f"{name} waits for another part"


def test_the_shell_keeps_the_files_the_model_keeps():
    """The model of GLOBIGNORE in test_linux_st_workers_split.py, against the real shell."""
    for name in worker_jobs(_jobs()):
        job = _jobs()[name]
        command = pytest_command(job)
        ignored = tuple(shell_ignored(job))
        expanded = set()
        for token in _shell_expanded(job):
            path = ROOT / token
            expanded |= {
                file.relative_to(ROOT).as_posix()
                for file in ([path] if path.is_file() else path.rglob("test_*.py"))
            }
        assert expanded == {
            file for file in existing_files() if is_worker(file) and covers(command, file, ignored)
        }, name


def test_pytest_itself_collects_every_system_and_worker_test_in_exactly_one_job():
    """The same real collection as for the Server parts, with the shell's own expansion."""
    commands = []
    for name in split_jobs(_jobs()):
        run, = [run for run in unrun_tests.runs(f"  {_jobs()[name].lstrip()}") if run.kind == unrun_tests.PYTHON]
        commands.append((
            *(f"--ignore-glob={value}" if is_glob else f"--ignore={value}" for is_glob, value in run.ignored),
            *_shell_expanded(_jobs()[name]),
        ))
    with ThreadPoolExecutor(len(commands) + 1) as pool:
        everything, *parts = pool.map(_collect, [ROOTS, *commands])
    # Sorted lists, not sets: a test that two jobs run is an error too.
    assert sorted(node for part in parts for node in part) == sorted(everything)


# ---- a part without a pass --------------------------------------------------------------------


@pytest.mark.parametrize("result", ["failure", "cancelled"], ids=["failed", "cancelled"])
def test_coverage_and_gate_are_not_green_when_a_part_did_not_pass(result):
    """docs/ci/contract.md, "Split jobs": a failed part named there fails coverage even if it
    uploaded readable outcomes, and the gate blocks on every part. A cancelled part leaves coverage without a verdict, and the gate reads
    its own latest run as cancelled."""
    coverage = _jobs()["windows-coverage"]
    needs = _needs(coverage)
    for name in _all_parts():
        assert name in needs, name
        results = {need: "success" for need in needs} | {name: result}
        if result == "cancelled" or name in _checked_by_coverage():
            assert _conclusion(coverage, "pull_request", False, results) != "success", name
        assert _problems({name: result}), name


def test_a_skipped_part_leaves_coverage_without_a_verdict():
    """Coverage must not start, and a commit whose only result for a part is a skip is not
    green. The gate's own rule for a skipped check is test_gate.py's."""
    jobs = _jobs()
    coverage = jobs["windows-coverage"]
    required = gate.load_policy()["required_checks"]
    needs = _needs(coverage)
    for name in _all_parts():
        results = {need: "success" for need in needs} | {name: "skipped"}
        assert _starts(coverage, "pull_request", False, results) is False, name
        runs = [
            {"id": number, "name": _key(job, "name"), "workflow": "pr.yml", "status": "completed",
             "conclusion": "skipped" if key == name else "success", "started_at": "2026-12-31T10:00:00Z"}
            for number, (key, job) in enumerate(jobs.items())
        ]
        assert gate.tier1_problems(runs, required), name


def test_a_part_missing_from_the_workflow_is_not_green():
    """A job that is gone from the workflow but still required: the gate waits for a check
    that never comes, and the coverage step names the job it requires."""
    real = _jobs()
    required = gate.load_policy()["required_checks"]
    for name in _all_parts():
        broken = {key: job for key, job in real.items() if key != name}
        head, _, body = broken["windows-coverage"].partition("\n    steps:")
        head = re.sub(rf"(?<=[\[ ]){re.escape(name)}(?=[,\]])", "", head)
        broken["windows-coverage"] = head + "\n    steps:" + body
        results = {need: "success" for need in _needs(broken["windows-coverage"])}
        if name in _checked_by_coverage():
            assert _conclusion(broken["windows-coverage"], "pull_request", False, results) != "success", name
        runs = [
            {"id": number, "name": _key(job, "name"), "workflow": "pr.yml", "status": "completed",
             "conclusion": "success", "started_at": "2026-12-31T10:00:00Z"}
            for number, job in enumerate(broken.values())
        ]
        assert gate.tier1_problems(runs, required), name


# ---- the names in the policy, the labels and the documentation --------------------------------


def test_the_ci_documentation_names_exactly_the_jobs_of_the_workflow():
    """The policy and the labels are checked by test_labels.py; this adds the two documents."""
    workflow = (ROOT / ".github/workflows/pr.yml").read_text(encoding="utf-8")
    names = _job_names(workflow)
    required = set(gate.load_policy()["required_checks"])
    assert required <= set(names)
    readme = (ROOT / "docs/ci/README.md").read_text(encoding="utf-8")
    labeling = (ROOT / "docs/ci/labeling.md").read_text(encoding="utf-8")
    everywhere = {
        name.strip()
        for path in (ROOT / ".github/workflows").glob("*.yml")
        for name in re.findall(r"^    name: (.+)$", path.read_text(encoding="utf-8"), re.MULTILINE)
    }

    # The README names every job of the workflow, and each row's label is that job's own.
    assert {name for name in names if f"`{name}`" in readme} == set(names)
    rows = re.findall(r"^\| `([^`]+)` \|[^\n]*\| ([^|\n]+) \| Enabled \|$", readme, re.MULTILINE)
    for name, label in rows:
        # A row without a gate label is a layer 1 check of the gate itself, not a job.
        if label.strip().startswith("`gate/"):
            assert name in required, name
            assert label.strip() == f"`{labels.GATE_LABELS[name]}`", name

    # The labeling document maps every required check to its gate label, and names no other job.
    documented = {
        job: label
        for label, job in re.findall(r"^\| `(gate/[\w-]+)` \| `([^`]+)`", labeling, re.MULTILINE)
    }
    assert {job: label for job, label in documented.items() if job in required} == labels.GATE_LABELS
    assert set(documented) <= everywhere
