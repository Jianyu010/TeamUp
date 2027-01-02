"""The split of ``3 · Windows ST`` into six jobs that run at once (#1031, #1118, #1129, tasks 326 and 332).

``windows-st-identity`` runs the DSH files of ``tests/integration``, ``windows-st-origins`` the member origin files,
``windows-st-chats`` the files about the mark of the owner's own chats, ``windows-st-joining`` the
files about joining, workers and message controls, ``windows-st-next-step`` the file about the next
step in every answer, and ``windows-st`` the rest of it and ``tests/plugin/mcp``. What a job runs is read from its command, and a new file has to be
in exactly one of them, whichever it is.
"""

from __future__ import annotations

import fnmatch
import re
import shlex
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

import pytest
from test_system_jobs import ROOT, _expanded, _jobs, _key, _needs, _problems

from scripts.ci import unrun_tests, windows_pytest
from tests._env import PROCESS_START_TIMEOUT, allow, minimal_env

REST, IDENTITY, CHATS, JOINING = "windows-st", "windows-st-identity", "windows-st-chats", "windows-st-joining"
NEXT_STEP, ORIGINS = "windows-st-next-step", "windows-st-origins"
PARTS = (REST, IDENTITY, CHATS, JOINING, NEXT_STEP, ORIGINS)
# What the one job ran before the split, as its command named it.
BEFORE = ("tests/integration", "tests/plugin/mcp")


def _files() -> set[str]:
    """The test files the one job ran."""
    files = {
        file for file, kind in unrun_tests.test_files(ROOT).items()
        if kind == unrun_tests.PYTHON and file.startswith(tuple(f"{path}/" for path in BEFORE))
    }
    assert len(files) > 40
    return files


# Files that do not exist yet, wherever they are added.
NEW = {
    "tests/integration/test_new.py", "tests/integration/new_test.py", "tests/integration/new/test_new.py",
    "tests/integration/test_dsh.py", "tests/integration/test_member_new.py",
    *(f"tests/integration/{name}{end}" for name in (
        "test_dsh_new", "test_member_origin_new", "test_own_chat_mark_new", "test_joining_new", "test_worker_new")
      for end in (".py", "/test_new.py", "/new_test.py", "/new/test_new.py", "/test_dsh_new.py")),
    "tests/integration/new/test_dsh_new.py", "tests/integration/new/test_member_origin_new.py",
    "tests/integration/new/test_dsh_new/test_new.py", "tests/plugin/mcp/test_new.py",
    "tests/plugin/mcp/new/test_new.py", "tests/plugin/mcp/test_dsh_new.py",
    "tests/plugin/mcp/test_member_origin_new/test_new.py",
    # Names like the ones the chats job takes, and the same name in other folders.
    "tests/integration/test_own_chat_new.py", "tests/integration/new/test_own_chat_mark.py",
    "tests/integration/new/test_own_chat_mark_new/test_new.py", "tests/plugin/mcp/test_own_chat_mark.py",
    # The same for the joining job.
    "tests/integration/test_join_new.py", "tests/integration/test_workers_new.py",
    "tests/integration/test_message_controls_new.py", "tests/integration/new/test_message_controls.py",
    *(f"{folder}/{name}.py" for folder in ("tests/integration/new", "tests/plugin/mcp")
      for name in ("test_joining_new", "test_worker_new", "test_joining_new/test_new", "test_worker_new/test_new")),
    "tests/plugin/mcp/test_message_controls.py",
}


def _windows_runs() -> dict[str, list[unrun_tests.Run]]:
    """What each Windows job passes to pytest."""
    return {
        name: [run for run in unrun_tests.runs(f"  {job.lstrip()}") if run.kind == unrun_tests.PYTHON]
        for name, job in _jobs().items() if _key(job, "runs-on").startswith("windows")
    }


def _part(name: str) -> unrun_tests.Run:
    runs = _windows_runs()
    assert name in runs, f"the workflow has no Windows job {name}"
    (run,) = runs[name]
    return run


def test_every_file_of_the_former_job_is_in_exactly_one_windows_job():
    runs = _windows_runs()
    for file in sorted(_files() | NEW):
        found = [name for name, commands in runs.items() for run in commands if run.covers(file)]
        assert len(found) == 1 and found[0] in PARTS, (file, found)


@pytest.mark.parametrize("name, prefix", [(IDENTITY, "test_dsh_"), (ORIGINS, "test_member_origin_")],
                         ids=["identity", "origins"])
def test_the_identity_and_origins_jobs_run_exactly_their_files(name, prefix):
    """Together they took 16 minutes 45 s of the 20, so neither may take the other's files again (task 332)."""
    planned = {file for file in _files() if file.startswith(f"tests/integration/{prefix}")}
    assert len(planned) >= 4, planned
    assert {file for file in _files() if _part(name).covers(file)} == planned


def test_the_chats_job_runs_exactly_the_files_about_the_mark_of_own_chats():
    """They take 12 to 13 minutes, more than the other files leave free in their job (#1118)."""
    planned = {file for file in _files() if file.startswith("tests/integration/test_own_chat_mark")}
    assert len(planned) >= 3, planned
    assert {file for file in _files() if _part(CHATS).covers(file)} == planned


def test_the_joining_job_runs_exactly_the_joining_worker_and_message_control_files():
    """With them the former job did not get through its files in 20 minutes any more (#1129)."""
    groups = ("tests/integration/test_joining_", "tests/integration/test_worker_",
              "tests/integration/test_message_controls.py")
    planned = {file for file in _files() if file.startswith(groups)}
    assert all(any(file.startswith(group) for file in planned) for group in groups), planned
    assert {file for file in _files() if _part(JOINING).covers(file)} == planned


def test_the_next_step_job_runs_exactly_its_file():
    """It took most of what the former job still had (task 326)."""
    file = "tests/integration/test_next_step_in_every_answer.py"
    assert (ROOT / file).is_file()
    assert {name for name in _files() if _part(NEXT_STEP).covers(name)} == {file}


def test_the_jobs_run_nothing_that_the_former_job_did_not_run():
    others = set(unrun_tests.test_files(ROOT)) - _files()
    for name in PARTS:
        assert [file for file in sorted(others) if _part(name).covers(file)] == [], name


def test_pytest_itself_collects_every_test_in_exactly_one_of_the_jobs():
    """The checks above read the command; a hook in a conftest can undo its --ignore-glob."""
    def collect(arguments: tuple[str, ...]) -> list[str]:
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

    commands = [
        (*(f"--ignore-glob={value}" if is_glob else f"--ignore={value}" for is_glob, value in run.ignored),
         *_expanded(run.paths))
        for run in map(_part, PARTS)
    ]
    with ThreadPoolExecutor(len(commands) + 1) as pool:
        whole, *parts = pool.map(collect, [BEFORE, *commands])
    # Sorted lists, not sets: a test that two jobs run is an error too.
    assert sorted(node for part in parts for node in part) == sorted(whole)


def _excluded(name: str) -> tuple[list[str], list[str]]:
    """The paths and the ignored globs of the step that runs a part's listed exclusions."""
    (command,) = re.findall(r"windows_pytest run-excluded (.+?) 2>&1", _jobs()[name].replace("\\\n", " "))
    words = shlex.split(command)
    assert words[:2] == ["--out", f"results/{name}.excluded.jsonl"]
    return (
        [word for word in words[2:] if not word.startswith("-")],
        [word.removeprefix("--ignore-glob=") for word in words[2:] if word.startswith("-")],
    )


@pytest.mark.parametrize("name", PARTS)
def test_each_job_runs_the_listed_exclusions_of_its_own_files(name):
    run = _part(name)
    paths, ignored = _excluded(name)
    assert (paths, [(True, value) for value in ignored]) == (run.paths, run.ignored)


def test_a_listed_exclusion_in_any_file_runs_in_the_job_that_leaves_it_out():
    """That step reads a glob with other code than pytest does, above all in a subfolder."""
    def expanded(paths: list[str], file: str) -> list[str]:
        """What the shell makes of the paths, as far as it leads to ``file``."""
        above = ["/".join(file.split("/")[:end]) for end in range(1, file.count("/") + 2)]
        return [
            found for path in paths for found in above
            if found.count("/") == path.count("/") and fnmatch.fnmatchcase(found, path)
        ]

    for file in sorted(_files() | NEW):
        found = []
        for name in PARTS:
            paths, ignored = _excluded(name)
            if windows_pytest.under(f"{file}::test_a", expanded(paths, file), ignored):
                found.append(name)
        assert found == [name for name in PARTS if _part(name).covers(file)], file
        assert len(found) == 1, (file, found)


@pytest.mark.parametrize("name", PARTS)
def test_each_part_has_20_minutes_for_its_tests(name):
    """A part that grows too long is split again, and its limit stays."""
    (step,) = re.findall(r"- name: Run the tests, without the listed exclusions\n((?: {8}.*\n| *\n)+)", _jobs()[name])
    assert "timeout-minutes: 20\n" in step


def test_the_jobs_run_at_once():
    for name in PARTS:
        _part(name)
        assert not set(_needs(_jobs()[name])) & set(PARTS), f"{name} waits for another part"


# The chat tests of both platforms are in the summary (#1118).
SUMMARIZED = (*PARTS, "linux-st-chats")


def test_the_summary_job_needs_every_part_and_is_green_when_every_job_passed():
    assert set(SUMMARIZED) <= set(_needs(_jobs()["system-test-results"]))
    assert _problems({}) == []


@pytest.mark.parametrize("event", ["pull_request", "workflow_dispatch"])
@pytest.mark.parametrize("result", ["failure", "cancelled", "skipped", None],
                         ids=["failed", "cancelled", "skipped", "missing"])
@pytest.mark.parametrize("name", SUMMARIZED)
def test_the_summary_job_is_red_when_a_part_did_not_pass(name, result, event):
    """A skipped or missing check has no verdict of its own, so an earlier pass would stand in for it."""
    label = _key(_jobs()["system-test-results"], "name")
    problems = _problems({name: result}, event)
    assert any(label in problem for problem in problems), problems


@pytest.mark.parametrize("name", PARTS)
def test_the_coverage_job_waits_for_each_part_and_reads_its_outcomes(name):
    reader = _jobs()["windows-coverage"]
    assert name in _needs(reader)
    read = reader.split("--windows ", 1)[1].replace("\\", " ").split()
    for file in (f"{name}.jsonl", f"{name}.excluded.jsonl"):
        assert read.count(f"outcomes/outcomes-{name}/{file}") == 1, file
