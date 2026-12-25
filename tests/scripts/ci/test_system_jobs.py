"""The two jobs per platform that share tests/system (docs/ci/contract.md, #856)."""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.ci import unrun_tests, windows_pytest
from tests._env import PROCESS_START_TIMEOUT, allow, minimal_env

ROOT = Path(__file__).resolve().parents[3]
CONSOLE = "tests/system/test_console_*.py"


def _script(job: str) -> str:
    workflow = (ROOT / ".github/workflows/pr.yml").read_text(encoding="utf-8")
    (body,) = re.findall(rf"\n  {job}:\n(.*?)(?=\n  [\w-]+:\n|\Z)", workflow, re.DOTALL)
    return body


def _files() -> list[str]:
    files = [
        path.relative_to(ROOT).as_posix()
        for pattern in unrun_tests.PATTERNS[unrun_tests.PYTHON]
        for path in (ROOT / "tests/system").rglob(pattern)
    ]
    assert len(files) > 20
    # Files that do not exist yet land in one job too, wherever they are added.
    return [
        *files,
        "tests/system/test_console_new.py",
        "tests/system/test_new.py",
        "tests/system/new_test.py",
        "tests/system/new/test_console_new.py",
        "tests/system/new/test_new.py",
    ]


@pytest.mark.parametrize("platform", ["linux", "windows"])
def test_every_system_test_file_is_in_exactly_one_job(platform):
    console, cross = (
        next(run for run in unrun_tests.runs(f"  {job}:\n{_script(job)}")
             if run.kind == unrun_tests.PYTHON)
        for job in (f"{platform}-st-console", f"{platform}-st-cross")
    )
    assert (console.paths, console.ignored) == ([CONSOLE], [])
    assert (cross.paths, cross.ignored) == (["tests/system"], [(True, CONSOLE)])
    for file in _files():
        assert console.covers(file) != cross.covers(file), file


def test_pytest_itself_leaves_the_console_files_out_of_the_cross_component_job():
    """The check above reads the command; a hook in a conftest can undo its --ignore-glob."""
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider",
         f"--ignore-glob={CONSOLE}", "tests/system"],
        cwd=ROOT, env=minimal_env(), capture_output=True, text=True, check=False,
        timeout=allow(2 * PROCESS_START_TIMEOUT),
    )
    assert result.returncode == 0, result.stdout[-2000:] + result.stderr[-2000:]
    collected = {line.split("::", 1)[0] for line in result.stdout.splitlines() if "::" in line}
    expected = {
        path.relative_to(ROOT).as_posix()
        for pattern in unrun_tests.PATTERNS[unrun_tests.PYTHON]
        for path in (ROOT / "tests/system").rglob(pattern)
    }
    console = {path.relative_to(ROOT).as_posix() for path in ROOT.glob(CONSOLE)}
    assert collected == expected - console


def test_the_windows_jobs_run_their_own_listed_exclusions():
    console = _script("windows-st-console").split("windows_pytest run-excluded", 1)[1]
    cross = _script("windows-st-cross").split("windows_pytest run-excluded", 1)[1]
    assert f".excluded.jsonl {CONSOLE} 2>&1" in console
    assert f".excluded.jsonl --ignore-glob='{CONSOLE}' tests/system 2>&1" in cross
    # The shell expands the pattern for the Console job.
    expanded = [path.relative_to(ROOT).as_posix() for path in ROOT.glob(CONSOLE)]
    listed = windows_pytest.listed(ROOT / ".github/ci/policy.json")
    nodes = [node for node in listed if node.startswith("tests/system/")]
    assert nodes
    for node in nodes:
        assert windows_pytest.under(node, expanded, []) != windows_pytest.under(
            node, ["tests/system"], [CONSOLE]
        ), node
