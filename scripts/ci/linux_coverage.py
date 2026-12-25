"""Judge the Linux unit jobs' coverage together (docs/ci/contract.md, "Linux unit coverage").

    NEEDS='{"linux-ut": {"result": "success"}, ...}' \
        python -m scripts.ci.linux_coverage --dir coverage

``NEEDS`` is the workflow's ``needs`` context: one entry per unit job. Job ``<job>`` leaves its
part at ``<dir>/coverage-<job>/<job>.coverage``. The parts are combined and held to
``fail_under`` in the root ``pyproject.toml`` only when every job passed and every part is there,
readable, not empty and unlike the others. Needs the ``coverage`` package of the workspace.
"""

from __future__ import annotations

import argparse
import json
import os
import tempfile
from pathlib import Path
from typing import Any

import coverage
from coverage.exceptions import CoverageException
from coverage.results import should_fail_under

ROOT = Path(__file__).resolve().parents[2]
CONFIG = ROOT / "pyproject.toml"


def _measured(part: Path) -> dict[str, list[int]]:
    """The executed lines of each file in a part; files with none are left out."""
    data = coverage.CoverageData(basename=str(part))
    try:
        data.read()
        lines = {file: sorted(data.lines(file) or []) for file in data.measured_files()}
    finally:
        data.close()
    return {file: numbers for file, numbers in lines.items() if numbers}


def problems(needs: dict[str, Any], folder: Path) -> list[str]:
    """Why the parts cannot be judged; empty when they can."""
    found = [] if needs else ["no unit job is named in NEEDS"]
    seen: dict[str, dict[str, list[int]]] = {}
    expected = set()
    for job, state in needs.items():
        if state.get("result") != "success":
            found.append(f"{job} ended {state.get('result')}")
        part = folder / f"coverage-{job}" / f"{job}.coverage"
        expected.add(part)
        if not part.is_file():
            found.append(f"{job} left no coverage file ({part})")
            continue
        try:
            lines = _measured(part)
        except CoverageException as error:
            found.append(f"{job}: unreadable coverage file: {error}")
            continue
        if not lines:
            found.append(f"{job}: the coverage file holds no measured line")
        found += [
            f"{job} and {other} hold the same measurements"
            for other, others in seen.items()
            if lines and others == lines
        ]
        seen[job] = lines
    found += [
        f"{file} belongs to no job in NEEDS"
        for file in sorted(folder.rglob("*"))
        if file.is_file() and file not in expected
    ]
    return found


def judge(parts: list[Path], config: Path) -> int:
    """Combine the parts, print the report and hold the total to the minimum."""
    with tempfile.TemporaryDirectory() as scratch:
        combined = coverage.Coverage(
            data_file=str(Path(scratch) / "combined"), config_file=str(config)
        )
        minimum = float(combined.get_option("report:fail_under") or 0)
        if not minimum:
            print(f"::error::{config.name} sets no fail_under for coverage")
            return 1
        try:
            combined.combine([str(part) for part in parts], strict=True, keep=True)
            total = combined.report(show_missing=True, skip_covered=True)
        except CoverageException as error:
            print(f"::error::Linux coverage cannot be reported: {error}")
            return 1
        finally:
            combined.get_data().close()
        # The comparison `pytest --cov` and `coverage report` make.
        precision = int(combined.get_option("report:precision") or 0)
        if should_fail_under(total, minimum, precision):
            print(f"::error::Linux unit coverage is {total:.2f}%, below fail_under={minimum:g}")
            return 1
    print(f"Linux unit coverage is {total:.2f}% (fail_under={minimum:g}, {len(parts)} parts)")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dir", type=Path, required=True)
    folder = parser.parse_args(argv).dir
    needs = json.loads(os.environ["NEEDS"])
    found = problems(needs, folder)
    for problem in found:
        print(f"::error::Linux coverage: {problem}")
    if found:
        return 1
    return judge([folder / f"coverage-{job}" / f"{job}.coverage" for job in needs], CONFIG)


if __name__ == "__main__":
    raise SystemExit(main())
