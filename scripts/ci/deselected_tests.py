"""Fail when every job deselects a test that is not listed (docs/ci/contract.md, "Test files no job runs").

    python -m scripts.ci.deselected_tests [--root DIR] [--policy FILE]

``unrun_tests`` answers for whole files by reading text. This check answers for single
tests: pytest collects what each workflow command collects, with the same paths, markers
and other selection, and reports what it selected and what it deselected. A test that some
command deselects and none selects must be under an entry of ``manual_tests`` in
``.github/ci/policy.json``: its file, a directory, or its exact node ID. An entry whose
tests a job does select is an error, and so is a node ID that no command collects.

The module is also the pytest plugin that reports the collection. Nothing is run.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from scripts.ci import unrun_tests

ROOT = unrun_tests.ROOT
# Seconds for one collection; all of them together take well under a minute.
LIMIT = 150
# What the workflow commands take from these is passed as arguments, or named in the contract.
DROPPED = (
    "PYTEST_ADDOPTS", "TEAMUP_SCENARIOS", "TEAMUP_SCENARIO_ONLY", "TEAMUP_SCENARIO_EXCLUDE",
)


class _Recorder:
    def __init__(self, path: str) -> None:
        self._path = Path(path)
        self._deselected: list[str] = []

    def pytest_deselected(self, items: Any) -> None:
        self._deselected += [item.nodeid for item in items]

    def pytest_collection_finish(self, session: Any) -> None:
        found = {
            "selected": [item.nodeid for item in session.items],
            "deselected": self._deselected,
        }
        self._path.write_text(json.dumps(found), encoding="utf-8")


def pytest_addoption(parser: Any) -> None:
    parser.addoption("--selection-file", help="Write the selected and deselected node IDs here.")


def pytest_configure(config: Any) -> None:
    path = config.getoption("--selection-file")
    if path:
        config.pluginmanager.register(_Recorder(path), "teamup-selection-recorder")


def commands(
    root: Path, runs: list[unrun_tests.Run]
) -> list[tuple[list[str], str, list[unrun_tests.Run]]]:
    """The pytest arguments, TEAMUP_SCENARIOS value and runs of each different selection."""
    groups: dict[tuple[str, tuple[str, ...]], list[unrun_tests.Run]] = {}
    for run in runs:
        if run.kind != unrun_tests.PYTHON or not run.paths:
            continue
        options = [
            f"--ignore{'-glob' if is_glob else ''}={value}" for is_glob, value in run.ignored
        ]
        if run.deselected:
            options += ["-m", " and ".join(f"not {name}" for name in sorted(run.deselected))]
        key = (",".join(sorted(run.suites)), (*options, *run.selection))
        groups.setdefault(key, []).append(run)
    found = []
    for (suites, options), alike in sorted(groups.items()):
        expanded: set[str] = set()
        for path in {path for run in alike for path in run.paths}:
            # As the shell does, a pattern that matches nothing stays, and pytest refuses it.
            files = [item.relative_to(root).as_posix() for item in root.glob(path)]
            expanded.update(files or [path])
        found.append(([*options, *sorted(expanded)], suites, alike))
    return found


def collect(root: Path, arguments: list[str], suites: str) -> tuple[set[str], set[str]]:
    """The node IDs pytest selects and deselects; raises RuntimeError when it cannot tell."""
    env = {name: value for name, value in os.environ.items() if name not in DROPPED}
    env["PYTHONPATH"] = os.pathsep.join(
        [str(ROOT), *filter(None, [env.get("PYTHONPATH")])]
    )
    if suites:
        env["TEAMUP_SCENARIOS"] = suites
    shown = "pytest " + " ".join(arguments)
    with tempfile.TemporaryDirectory(prefix="tu-selection-") as folder:
        file = Path(folder) / "selection.json"
        try:
            result = subprocess.run(
                [
                    sys.executable, "-m", "pytest", "--collect-only", "-qq",
                    "-p", "no:cacheprovider", "-p", "scripts.ci.deselected_tests",
                    f"--selection-file={file}", *arguments,
                ],
                cwd=root, env=env, capture_output=True, text=True, encoding="utf-8",
                errors="replace", check=False, timeout=LIMIT,
            )
        except subprocess.TimeoutExpired as error:
            raise RuntimeError(f"collecting `{shown}` took over {LIMIT} s") from error
        # 5: everything was deselected, which is what this check is about.
        if result.returncode not in (0, 5) or not file.exists():
            sys.stderr.write(result.stdout[-4000:] + result.stderr[-4000:])
            raise RuntimeError(f"collecting `{shown}` ended with {result.returncode}")
        found = json.loads(file.read_text(encoding="utf-8"))
    return set(found["selected"]), set(found["deselected"])


def _covers(entry: str, node: str) -> bool:
    if "::" in entry:
        return node == entry
    file = node.split("::", 1)[0]
    return file == entry or file.startswith(entry + "/")


def problems(root: Path = ROOT, policy: Path | None = None) -> tuple[list[str], set[str]]:
    """One line for each unlisted test and wrong entry, and every test no job selects."""
    data = json.loads((policy or root / unrun_tests.POLICY).read_text(encoding="utf-8"))
    manual = data.get("manual_tests", {})
    if not isinstance(manual, dict):
        return ["manual_tests must map a path or node ID to the reason no job runs it"], set()
    runs, issues = unrun_tests.workflow_runs(root, data)
    excluded = data.get("windows_exclusions", {}).get("pytest", {})
    selected: set[str] = set()
    deselected: set[str] = set()
    for arguments, suites, alike in commands(root, runs):
        try:
            chosen, left = collect(root, arguments, suites)
        except RuntimeError as error:
            issues.append(str(error))
            continue
        # The Windows jobs' plugin deselects the listed exclusions, so only a command without
        # it selects them.
        dropped = {
            node for node in chosen.intersection(excluded)
            if not any(
                run.covers(node.split("::", 1)[0]) for run in alike if not run.excluding
            )
        }
        selected |= chosen - dropped
        deselected |= left | dropped
    if issues:  # what was not collected would look unlisted or stale
        return issues, set()
    if not selected:
        return ["no job selects any test; the workflows were not read as expected"], set()
    nowhere = deselected - selected
    for entry in sorted(manual):
        ran = sorted(node for node in selected if _covers(entry, node))
        if ran:
            issues.append(
                f"manual_tests entry {entry} lists tests a job runs; narrow or remove it: "
                + ", ".join(ran[:5]) + (f" and {len(ran) - 5} more" if len(ran) > 5 else "")
            )
        elif "::" in entry and entry not in nowhere:
            issues.append(f"manual_tests entry {entry} matches no collected test; remove it")
    issues += [
        f"every job that collects {node} deselects it"
        for node in sorted(nowhere)
        if not any(_covers(entry, node) for entry in manual)
    ]
    return issues, nowhere


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--policy", type=Path)
    args = parser.parse_args(argv)
    issues, nowhere = problems(args.root, args.policy)
    for node in sorted(nowhere):
        print(f"no job runs {node}")
    for issue in issues:
        print(f"::error::{issue}")
    if issues:
        print(
            "Let a job run the test, or list its node ID under manual_tests in "
            f"{unrun_tests.POLICY} with the reason and the command that runs it by hand "
            "(docs/ci/contract.md, \"Test files no job runs\")."
        )
    return 1 if issues else 0


if __name__ == "__main__":
    sys.exit(main())
