"""Fail when a test file runs in no CI job (docs/ci/contract.md, "Test files no job runs").

    python3 -m scripts.ci.unrun_tests [--root DIR] [--policy FILE]

A Python test file (``test_*.py``, ``*_test.py``) under ``tests/`` must be at or below a path
some workflow step passes to ``pytest``, in a job that does not deselect every test in it by
marker. A Node test file (``*.test.cjs``, ``*.test.mjs``, ``*.test.js``) must be at or below
a path named in a step that runs ``node --test``. A file no job runs must be under an entry
of ``manual_tests`` in ``.github/ci/policy.json``, which maps a path to the reason and the
command that runs it by hand. An entry whose reason lacks that command, one that matches no
test file, and one with a file that a job does run are errors. So is a file named like a test
that no job would collect: one outside ``tests/``, or one with another runner's naming.

What the check cannot see is listed under "Limits" in the contract. Standard library only.
"""

from __future__ import annotations

import argparse
import ast
import fnmatch
import json
import os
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
# Names another runner would collect and the Node steps do not.
STRAY = (
    "*.spec.js", "*.spec.cjs", "*.spec.mjs", "*.spec.ts", "*.spec.tsx",
    "*.test.ts", "*.test.tsx", "*.test.jsx",
)
# tests/scenarios/conftest.py collects a suite only when TEAMUP_SCENARIOS names it.
SCENARIOS = "tests/scenarios"
# Events that start a workflow without a person; ``cadence`` in the policy adds the suites
# that gate-tick.yml dispatches on schedule.
TRIGGERS = re.compile(
    r"^on:.*\b(pull_request|push|schedule)\b|^  (pull_request|push|schedule):", re.MULTILINE
)
PRUNED = {"node_modules", "dist", "build", "__pycache__"}
# Commands that name a path without running it.
INERT = ("echo", "ls", "cat", "test", "[", ":")

_ON = re.compile(r"^on:.*?(?=^\S)", re.MULTILINE | re.DOTALL)
_JOB = re.compile(r"^  (?=[\w-]+:\s*$)", re.MULTILINE)
_STEP = re.compile(r"^\s*- (?=[\w-]+:)", re.MULTILINE)
_NEVER = re.compile(r"^\s*if:\s*(?:\$\{\{\s*)?false(?:\s*\}\})?\s*$", re.MULTILINE)
_PYTEST = re.compile(r"(?<![\w.])pytest(?=\s)")
_END = re.compile(r"\s(?:&&|\|\||\||;)(?=\s|$)|;|\n")
# A tests/ path given as an argument, not as the value of an option such as --deselect=.
_PATH = re.compile(r"(?<![\w./=-])tests(?:/[\w.*?\[\]-]+)+")
_IGNORE = re.compile(r"--ignore(-glob)?[=\s]\s*['\"]?([^\s'\"]+)")
_NOT = re.compile(r"-m\s+\\?['\"]?not\s+(\w+)")
_SUITES = re.compile(r"TEAMUP_SCENARIOS[:=]\s*['\"]?([\w,]+)")
_HOW = re.compile(r"`[^`]*\b(?:pytest|npm|node)\b[^`]*`")


def _under(file: str, path: str) -> bool:
    return file == path or file.startswith(path + "/")


def _matches(file: str, path: str) -> bool:
    if any(char in path for char in "*?["):
        return fnmatch.fnmatchcase(file, path)
    return _under(file, path)


def _ignored(file: str, is_glob: bool, value: str) -> bool:
    value = value.removeprefix("./")
    if not is_glob:
        return _under(file, value)
    # pytest tries the glob on every directory it enters, as an absolute path.
    parts = file.split("/")
    return any(
        fnmatch.fnmatchcase(candidate, value)
        for end in range(1, len(parts) + 1)
        for candidate in ("/".join(parts[:end]), "/root/" + "/".join(parts[:end]))
    )


class Run:
    """The paths one workflow step passes to a test runner, and what it leaves out."""

    def __init__(
        self,
        kind: str,
        paths: list[str],
        ignored: list[tuple[bool, str]] | None = None,
        deselected: set[str] | None = None,
        suites: set[str] | None = None,
    ):
        self.kind, self.paths = kind, paths
        self.ignored = ignored or []
        self.deselected = deselected or set()
        self.suites = suites or set()

    def covers(self, file: str, marks: set[str] | frozenset[str] = frozenset()) -> bool:
        """Whether the step runs ``file``, whose every test carries ``marks``."""
        if self.deselected & marks:
            return False
        if any(_ignored(file, is_glob, value) for is_glob, value in self.ignored):
            return False
        in_suite = _under(file, SCENARIOS) and file.count("/") > 2
        if in_suite and file.split("/")[2] not in self.suites:
            return False
        return any(_matches(file, path) for path in self.paths)


def _script(step: str) -> str | None:
    """A step's shell script as one command per line, or None when it has none."""
    _, colon, script = step.partition("run:")
    if not colon:
        return None
    if script.lstrip().startswith(">"):
        return " ".join(script.split("\n")[1:])
    return re.sub(r"\\\n", " ", script)


def _addopts(text: str) -> set[str]:
    return {
        marker
        for line in text.splitlines()
        if "PYTEST_ADDOPTS" in line
        for marker in _NOT.findall(line)
    }


def _uncommented(workflow: str) -> str:
    return "\n".join(
        line for line in workflow.splitlines() if not line.lstrip().startswith("#")
    )


def runs(workflow: str) -> list[Run]:
    """Every pytest and ``node --test`` step of one workflow's text that can run."""
    text = _uncommented(workflow)
    head, _, body = text.partition("\njobs:\n")
    found = []
    for job in _JOB.split(body or text):
        header, _, steps = job.partition("steps:")
        if _NEVER.search(header):
            continue
        suites = {name for group in _SUITES.findall(job) for name in group.split(",")}
        deselected = _addopts(head) | _addopts(header)
        for step in _STEP.split(steps or header):
            script = _script(step)
            if script is None or _NEVER.search(step.partition("run:")[0]):
                continue
            if NODE in script:
                lines = [
                    line for line in script.splitlines()
                    if not line.strip().startswith(tuple(word + " " for word in INERT))
                ]
                found.append(Run(NODE, _PATH.findall("\n".join(lines))))
            for match in _PYTEST.finditer(script):
                rest = script[match.end():]
                end = _END.search(rest)
                command = rest[: end.start()] if end else rest
                found.append(Run(
                    PYTHON,
                    _PATH.findall(command),
                    [(bool(glob), value) for glob, value in _IGNORE.findall(command)],
                    deselected | _addopts(step) | set(_NOT.findall(command)),
                    suites,
                ))
    return found


def scheduled(workflow: str, name: str, cadence: Any) -> bool:
    """Whether a workflow starts without a person: by an event, or by the gate's cadence."""
    block = _ON.search(_uncommented(workflow) + "\nend:")
    if block and TRIGGERS.search(block.group()):
        return True
    return isinstance(cadence, dict) and name in cadence


def _marks(node: ast.expr) -> set[str]:
    """Marker names in ``pytest.mark.x``, ``pytest.mark.x(...)`` or a list of them."""
    if isinstance(node, ast.List | ast.Tuple):
        return {name for item in node.elts for name in _marks(item)}
    if isinstance(node, ast.Call):
        node = node.func
    if (
        isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Attribute)
        and node.value.attr == "mark"
    ):
        return {node.attr}
    return set()


def file_marks(path: Path) -> set[str]:
    """The markers every test in a Python test file carries."""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError, ValueError):
        return set()
    module: set[str] = set()
    tests: list[set[str]] = []

    def visit(body: list[ast.stmt], inherited: set[str]) -> None:
        for node in body:
            decorated = {
                name
                for decorator in getattr(node, "decorator_list", [])
                for name in _marks(decorator)
            }
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                if node.name.startswith("test"):
                    tests.append(inherited | decorated)
            elif isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
                visit(node.body, inherited | decorated)

    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "pytestmark"
            for target in node.targets
        ):
            module |= _marks(node.value)
    visit(tree.body, set())
    return module | (set.intersection(*tests) if tests else set())


def _walk(root: Path) -> list[str]:
    files = []
    for folder, folders, names in os.walk(root):
        folders[:] = [
            name for name in folders if not name.startswith(".") and name not in PRUNED
        ]
        files += [(Path(folder) / name).relative_to(root).as_posix() for name in names]
    return files


def _kind(file: str) -> str | None:
    name = file.rsplit("/", 1)[-1]
    for kind, patterns in PATTERNS.items():
        if any(fnmatch.fnmatchcase(name, pattern) for pattern in patterns):
            return kind
    return None


def test_files(root: Path) -> dict[str, str]:
    """Each test file under ``tests/``, as a POSIX path from ``root``, with its runner."""
    return {
        "tests/" + file: kind
        for file in _walk(root / "tests")
        if (kind := _kind(file))
    }


def misnamed(root: Path) -> list[str]:
    """Files named like tests that no job would collect."""
    issues = []
    for file in sorted(_walk(root)):
        name = file.rsplit("/", 1)[-1]
        stray = any(fnmatch.fnmatchcase(name, pattern) for pattern in STRAY)
        if not _under(file, "tests") and (stray or _kind(file)):
            issues.append(f"{file} is named like a test but is outside tests/; move it there")
        elif stray:
            issues.append(
                f"{file} is not named as the Node steps collect; "
                f"use one of {', '.join(PATTERNS[NODE])}"
            )
    return issues


def problems(root: Path = ROOT, policy: Path | None = None) -> list[str]:
    """One line for each test file no job runs and each wrong ``manual_tests`` entry."""
    data = json.loads((policy or root / POLICY).read_text(encoding="utf-8"))
    manual: Any = data.get("manual_tests", {})
    if not isinstance(manual, dict):
        return ["manual_tests must map a path under tests/ to the reason no job runs it"]
    found = []
    folder = root / ".github/workflows"
    for workflow in sorted([*folder.glob("*.yml"), *folder.glob("*.yaml")]):
        text = workflow.read_text(encoding="utf-8")
        if scheduled(text, workflow.stem, data.get("cadence")):
            found += runs(text)
    files = test_files(root)
    marks = {
        file: file_marks(root / file) for file, kind in files.items() if kind == PYTHON
    }
    run_files = {
        file
        for file, kind in files.items()
        if any(run.kind == kind and run.covers(file, marks.get(file, set())) for run in found)
    }
    issues = []
    for entry, reason in sorted(manual.items()):
        listed = {file for file in files if _under(file, entry)}
        if not (isinstance(reason, str) and _HOW.search(reason)):
            issues.append(
                f"manual_tests entry {entry} needs a reason that gives, in backticks, "
                "the pytest, npm or node command that runs it by hand"
            )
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
    return issues + misnamed(root)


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
