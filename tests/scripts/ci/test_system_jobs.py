"""The jobs per platform that share tests/system (docs/ci/contract.md, #856, #992).

Which files a job runs is read from its command, so neither a new test file nor a new job has
to be added here.
"""

from __future__ import annotations

import json
import re
import shlex
import subprocess
import sys
import textwrap
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from scripts.ci import gate, unrun_tests, windows_pytest
from tests._env import PROCESS_START_TIMEOUT, allow, minimal_env

ROOT = Path(__file__).resolve().parents[3]
SYSTEM = "tests/system"
CONSOLE = "tests/system/test_console_*.py"
PLATFORMS = ("linux", "windows")


def _jobs() -> dict[str, str]:
    """The text of each job of the pull request workflow."""
    workflow = (ROOT / ".github/workflows/pr.yml").read_text(encoding="utf-8")
    parts = re.split(r"\n  (?=[a-z][a-z0-9-]*:\n)", workflow.split("\njobs:\n", 1)[1])
    return {part.strip().split(":", 1)[0]: part for part in parts}


def _key(job: str, key: str) -> str:
    found = re.search(rf"^    {key}: (.+)$", job, re.MULTILINE)
    return found[1].strip() if found else ""


def _needs(job: str) -> list[str]:
    return re.findall(r"[\w-]+", _key(job, "needs"))


def _existing() -> set[str]:
    files = {
        path.relative_to(ROOT).as_posix()
        for pattern in unrun_tests.PATTERNS[unrun_tests.PYTHON]
        for path in (ROOT / SYSTEM).rglob(pattern)
    }
    assert len(files) > 20
    return files


def _parts(platform: str) -> dict[str, unrun_tests.Run]:
    """The jobs of a platform that run files of tests/system, with what each one selects."""
    parts = {}
    for name, job in _jobs().items():
        if _key(job, "runs-on").startswith("windows") != (platform == "windows"):
            continue
        selected = [
            run for run in unrun_tests.runs(f"  {job.lstrip()}")
            if run.kind == unrun_tests.PYTHON and any(map(run.covers, _existing()))
        ]
        if selected:
            (parts[name],) = selected
    return parts


def _cross(platform: str) -> list[str]:
    """The parts that run the cross-component tests: all but the Console job."""
    return [name for name, run in _parts(platform).items() if run.paths != [CONSOLE]]


def _files(parts: dict[str, unrun_tests.Run]) -> set[str]:
    """The test files, and files that do not exist yet, wherever they are added."""
    named = {path for run in parts.values() for path in run.paths if path != SYSTEM}
    return _existing() | {
        "tests/system/test_new.py",
        "tests/system/new_test.py",
        "tests/system/new/test_new.py",
        # One more file for each pattern, and each name again in a folder of its own.
        *(path.replace("*", "new") for path in named),
        *(path.replace("*", "new").replace(SYSTEM, f"{SYSTEM}/new") for path in named),
    }


def _expanded(paths: list[str]) -> list[str]:
    """The paths as pytest receives them: the shell expands a pattern."""
    return [
        file for path in paths
        for file in (sorted(p.relative_to(ROOT).as_posix() for p in ROOT.glob(path))
                     if "*" in path else [path])
    ]


@pytest.mark.parametrize("platform, parts", [("linux", 3), ("windows", 1)])
def test_the_cross_component_tests_run_in_the_jobs_the_platform_has(platform, parts):
    """Linux splits the cross-component tests into three parts that run at once; Windows keeps
    its one job, as decided for #992."""
    jobs, cross = _jobs(), _cross(platform)
    assert len(cross) == parts, (platform, cross)
    for name in cross:
        assert not set(_needs(jobs[name])) & set(cross), f"{name} waits for another part"


@pytest.mark.parametrize("platform", PLATFORMS)
def test_every_system_test_file_is_in_exactly_one_job(platform):
    parts = _parts(platform)
    assert parts[f"{platform}-st-console"].paths == [CONSOLE]
    for file in sorted(_files(parts)):
        assert len([name for name, run in parts.items() if run.covers(file)]) == 1, file


def test_both_platforms_run_the_same_files_in_the_same_jobs_except_the_cross_parts():
    """Every job but the cross-component ones covers the same files on both platforms; the
    cross-component tests cover the same files too, split in three on Linux and whole on
    Windows."""
    split = [
        {name.removeprefix(platform): {file for file in _existing() if run.covers(file)}
         for name, run in _parts(platform).items()}
        for platform in PLATFORMS
    ]
    linux, windows = split
    cross_linux = set().union(*(files for name, files in linux.items() if name.startswith("-st-cross")))
    cross_windows = windows.pop("-st-cross")
    for name in [n for n in linux if n.startswith("-st-cross")]:
        del linux[name]
    assert linux == windows
    assert cross_linux == cross_windows


def test_pytest_itself_collects_every_system_test_in_exactly_one_job():
    """The checks above read the command; a hook in a conftest can undo its --ignore-glob."""
    def collect(arguments: tuple[str, ...]) -> list[str]:
        result = subprocess.run(
            [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider", *arguments],
            cwd=ROOT, env=minimal_env(), capture_output=True, text=True, check=False,
            timeout=allow(4 * PROCESS_START_TIMEOUT),
        )
        assert result.returncode == 0, result.stdout[-2000:] + result.stderr[-2000:]
        return [line for line in result.stdout.splitlines() if "::" in line]

    commands = {
        platform: {
            (*(f"--ignore-glob={value}" if is_glob else f"--ignore={value}" for is_glob, value in run.ignored),
             *_expanded(run.paths))
            for run in _parts(platform).values()
        }
        for platform in PLATFORMS
    }
    distinct = sorted({(SYSTEM,)}.union(*commands.values()))
    with ThreadPoolExecutor(4) as pool:
        collected = dict(zip(distinct, pool.map(collect, distinct), strict=True))
    assert {node.split("::", 1)[0] for node in collected[(SYSTEM,)]} == _existing()
    for platform in PLATFORMS:
        # Sorted lists, not sets: a test that two jobs run is an error too.
        together = sorted(node for command in commands[platform] for node in collected[command])
        assert together == sorted(collected[(SYSTEM,)]), platform


def test_the_windows_jobs_run_their_own_listed_exclusions():
    jobs, excluded = _jobs(), {}
    for name, run in _parts("windows").items():
        (command,) = re.findall(r"windows_pytest run-excluded (.+?) 2>&1", jobs[name].replace("\\\n", " "))
        words = shlex.split(command)
        assert words[:2] == ["--out", f"results/{name}.excluded.jsonl"]
        ignored = [word.removeprefix("--ignore-glob=") for word in words[2:] if word.startswith("-")]
        paths = [word for word in words[2:] if not word.startswith("-")]
        # The same files as the step that leaves these tests out.
        assert (paths, [(True, value) for value in ignored]) == (run.paths, run.ignored), name
        excluded[name] = (_expanded(paths), ignored)
    listed = windows_pytest.listed(ROOT / ".github/ci/policy.json")
    nodes = [node for node in listed if node.startswith(f"{SYSTEM}/")]
    assert nodes
    for node in nodes:
        assert len([name for name, selection in excluded.items()
                    if windows_pytest.under(node, *selection)]) == 1, node


# --- a part without a result ---------------------------------------------------------------------


def _starts(job: str, event: str, draft: bool, results: dict[str, str]) -> bool:
    """Whether GitHub starts a job, from its ``if`` and the results of the jobs it needs."""
    condition = re.sub(r"^\$\{\{|\}\}$", "", _key(job, "if")).strip()
    if not re.search(r"\b(always|cancelled|success|failure)\(\)", condition):
        condition = f"success() && ({condition or 'true'})"  # What GitHub adds by itself.
    for written, python in (
        ("needs.*.result", "results"), ("github.event_name", "event"),
        ("github.event.pull_request.draft", "draft"), ("&&", " and "), ("||", " or "),
    ):
        condition = condition.replace(written, python)
    condition = re.sub(r"!(?!=)", " not ", condition).strip()
    values = list(results.values())
    return bool(eval(condition, {"__builtins__": {}}, {
        "always": lambda: True, "cancelled": lambda: False, "true": True, "false": False,
        "success": lambda: all(value == "success" for value in values),
        "failure": lambda: "failure" in values,
        "contains": lambda items, item: item in items,
        "results": values, "event": event, "draft": draft,
    }))


def _conclusion(job: str, event: str, draft: bool, results: dict[str, str]) -> str:
    """How a job that needs the parts ends. Its script runs only if it is told their results."""
    if not _starts(job, event, draft, results):
        return "skipped"
    if "NEEDS: ${{ toJSON(needs) }}" not in job:
        return "success"  # Nothing says that it looks at the results, so expect the worst.
    (step,) = [step for step in job.split("\n      - ") if "toJSON(needs)" in step]
    script = textwrap.dedent(step.split("run: |\n", 1)[1])
    shell = [sys.executable, "-c"] if "shell: python" in step else ["bash", "-ec"]
    needs = {name: {"result": result, "outputs": {}} for name, result in results.items()}
    ended = subprocess.run(
        [*shell, script], cwd=ROOT, env={**minimal_env(), "NEEDS": json.dumps(needs)},
        capture_output=True, text=True, check=False, timeout=allow(PROCESS_START_TIMEOUT),
    )
    return "failure" if ended.returncode else "success"


def _problems(changed: dict[str, str | None], event: str = "pull_request", draft: bool = False) -> list[str]:
    """What the merge gate finds wrong with a run, after an all green run of the same commit.

    ``changed`` maps a job to its result, or to None when it has none at all.
    """
    jobs = _jobs()
    required = gate.load_policy()["required_checks"]
    parts = {name for platform in PLATFORMS for name in _cross(platform)}
    ended = {name: result for name in jobs if (result := changed.get(name, "success"))}
    for name, job in jobs.items():
        if name not in changed and parts & set(_needs(job)):
            told = {need: ended[need] for need in _needs(job) if need in ended}
            ended[name] = _conclusion(job, event, draft, told)
    names = {name: _key(job, "name") for name, job in jobs.items()}
    runs = [
        {"id": number * 1000 + i, "name": names[name], "workflow": "pr.yml", "status": "completed",
         "conclusion": conclusion, "started_at": f"2026-12-30T1{number}:00:00Z"}
        for number, conclusions in enumerate((dict.fromkeys(jobs, "success"), ended))
        for i, (name, conclusion) in enumerate(conclusions.items())
    ]
    return gate.tier1_problems(runs, [name for name in required if name in names.values()])


@pytest.mark.parametrize("event", ["pull_request", "workflow_dispatch"])
def test_a_full_run_with_every_part_passed_is_green(event):
    assert _problems({}, event) == []


@pytest.mark.parametrize("platform", PLATFORMS)
def test_every_part_is_a_required_check(platform):
    required = gate.load_policy()["required_checks"]
    for name in _parts(platform):
        assert _key(_jobs()[name], "name") in required, name


@pytest.mark.parametrize("result", [None, "skipped", "cancelled", "failure"],
                         ids=["missing", "skipped", "cancelled", "failed"])
@pytest.mark.parametrize("platform", PLATFORMS)
def test_a_part_without_a_pass_is_never_green_on_a_full_run(platform, result):
    """A skipped or missing check has no verdict, so an earlier pass would stand in for it."""
    green = [name for name in _cross(platform) if not _problems({name: result})]
    assert green == [], f"green although the result of these parts is {result}"


def test_a_run_by_hand_fails_too_when_a_part_was_skipped():
    for name in [*_cross("linux"), *_cross("windows")]:
        assert _problems({name: "skipped"}, "workflow_dispatch"), name


def test_a_draft_run_gives_no_verdict_on_the_parts():
    """The parts are skipped on a draft. Nothing that needs them may report a pass for them."""
    jobs = _jobs()
    parts = {name for platform in PLATFORMS for name in _cross(platform)}
    for name, job in jobs.items():
        if parts & set(_needs(job)):
            results = dict.fromkeys(_needs(job), "skipped")
            assert _conclusion(job, "pull_request", True, results) != "success", name
