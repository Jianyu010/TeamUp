"""Fail when a test file is in no CI job's path (docs/ci/contract.md, "Test files no job runs").

    python3 -m scripts.ci.unrun_tests [--root DIR] [--policy FILE]

A Python test file (``test_*.py``, ``*_test.py``) under ``tests/`` must be at or below a path
some workflow step passes to ``pytest``; a Node test file (``*.test.cjs``, ``*.test.mjs``,
``*.test.js``) must be at or below a path named in a step that runs ``node --test``. A file
neither covers must be under an entry of ``manual_tests`` in ``.github/ci/policy.json``, which
maps a path to the reason no job runs it. An entry with no reason, one that matches no test
file, or one whose files a job does run is itself an error.

The check reads paths only. It does not see a marker a job deselects, an environment gate or
a skip inside a test. Standard library only.
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import re
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
POLICY = ".github/ci/policy.json"
PYTHON, NODE = "pytest", "node --test"
PATTERNS = {
    PYTHON: ("test_*.py", "*_test.py"),
    NODE: ("*.test.cjs", "*.test.mjs", "*.test.js"),
}
# tests/conftest.py and tests/scenarios/conftest.py collect these only when a job names the
# suite itself, so a path above one of them (``pytest tests``) does not run its files.
NAMED_ONLY = ("tests/install", "tests/system", "tests/scenarios")
_STEP = re.compile(r"^\s*- ", re.MULTILINE)
_PYTEST = re.compile(r"(?<![\w.])pytest(?=\s)")
# A tests/ path given as an argument, not as the value of an option such as --deselect=.
_PATH = re.compile(r"(?<![\w./=-])tests(?:/[\w.*?\[\]-]+)+")
_IGNORE = re.compile(r"--ignore(-glob)?[=\s]\s*['\"]?([^\s'\"]+)")


def _under(file: str, path: str) -> bool:
    return file == path or file.startswith(path + "/")


def _matches(file: str, path: str) -> bool:
    if any(char in path for char in "*?["):
        return fnmatch.fnmatchcase(file, path)
    return _under(file, path)


class Run:
    """The paths one workflow step passes to a test runner, and what it ignores."""

    def __init__(self, kind: str, paths: list[str], ignored: list[tuple[bool, str]]):
        self.kind, self.paths, self.ignored = kind, paths, ignored

    def covers(self, file: str) -> bool:
        for is_glob, value in self.ignored:
            if fnmatch.fnmatchcase(file, value) if is_glob else _under(file, value):
                return False
        suite = next((name for name in NAMED_ONLY if _under(file, name)), None)
        return any(
            _matches(file, path) and (suite is None or _under(path, suite) or "*" in path)
            for path in self.paths
        )


def runs(workflow: str) -> list[Run]:
    """Every pytest and ``node --test`` step of one workflow's text."""
    text = "\n".join(
        line for line in workflow.splitlines() if not line.lstrip().startswith("#")
    )
    found = []
    for step in _STEP.split(text):
        _, colon, script = step.partition("run:")
        if not colon:
            continue
        if NODE in script:
            found.append(Run(NODE, _PATH.findall(script), []))
        if match := _PYTEST.search(script):
            command = script[match.end():]
            ignored = [(bool(glob), value) for glob, value in _IGNORE.findall(command)]
            found.append(Run(PYTHON, _PATH.findall(command), ignored))
    return found


def test_files(root: Path) -> dict[str, str]:
    """Each test file under ``tests/``, as a POSIX path from ``root``, with its runner."""
    files = {}
    for kind, patterns in PATTERNS.items():
        for pattern in patterns:
            for path in (root / "tests").rglob(pattern):
                relative = path.relative_to(root).as_posix()
                if path.is_file() and "/node_modules/" not in relative:
                    files[relative] = kind
    return files


def problems(root: Path = ROOT, policy: Path | None = None) -> list[str]:
    """One line for each test file no job runs and each wrong ``manual_tests`` entry."""
    data = json.loads((policy or root / POLICY).read_text(encoding="utf-8"))
    manual: Any = data.get("manual_tests", {})
    if not isinstance(manual, dict):
        return ["manual_tests must map a path under tests/ to the reason no job runs it"]
    found = [
        run
        for workflow in sorted((root / ".github/workflows").glob("*.yml"))
        for run in runs(workflow.read_text(encoding="utf-8"))
    ]
    files = test_files(root)
    run_files = {
        file
        for file, kind in files.items()
        if any(run.kind == kind and run.covers(file) for run in found)
    }
    issues = []
    for entry, reason in sorted(manual.items()):
        listed = {file for file in files if _under(file, entry)}
        if not (isinstance(reason, str) and reason.strip()):
            issues.append(f"manual_tests entry {entry} needs a reason")
        if not listed:
            issues.append(f"manual_tests entry {entry} matches no test file; remove it")
        elif listed & run_files:
            issues.append(
                f"manual_tests entry {entry} lists files a job runs; narrow or remove it: "
                + ", ".join(sorted(listed & run_files))
            )
    issues += [
        f"no CI job runs {file}"
        for file in sorted(files)
        if file not in run_files and not any(_under(file, entry) for entry in manual)
    ]
    return issues


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--policy", type=Path)
    args = parser.parse_args(argv)
    issues = problems(args.root, args.policy)
    for issue in issues:
        print(f"::error::{issue}")
    if issues:
        print(
            "Add each file's directory to the job that should run it in .github/workflows, "
            f"or list it under manual_tests in {POLICY} with the reason "
            "(docs/ci/contract.md, \"Test files no job runs\")."
        )
    return 1 if issues else 0


if __name__ == "__main__":
    sys.exit(main())
