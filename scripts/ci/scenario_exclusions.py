"""Print a suite's excluded scenario IDs, or report one that now passes.

    python -E -s -m scripts.ci.scenario_exclusions --suite nightly
    python -E -s -m scripts.ci.scenario_exclusions --suite nightly report --results DIR

Without a subcommand it reads the suite's ``windows_exclusions`` object from the
policy file and prints one ID per line, so a workflow can pass them to the runner
as ``TEAMUP_SCENARIO_EXCLUDE``. An entry whose reason does not start with
``covered-by:`` or ``no-equivalent:`` is an error. ``report`` reads the results
directory of the informational run of the excluded set and prints a
``::warning::`` for a listed ID that passed, so its entry can be removed.
Standard library only.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from scripts.ci import results
from scripts.ci.gate import POLICY_PATH

# The same rationale the pull request list uses (scripts/ci/windows_pytest.py).
PREFIXES = ("covered-by:", "no-equivalent:")


def _exclusions(args: argparse.Namespace) -> dict[str, str] | None:
    exclusions = results.windows_exclusions(args.suite, args.policy)
    if not isinstance(exclusions, dict):
        print(f"::error::windows_exclusions.{args.suite} must be an object of ID to reason")
        return None
    malformed = sorted(
        id_
        for id_, reason in exclusions.items()
        if not (isinstance(reason, str) and reason.startswith(PREFIXES))
    )
    for id_ in malformed:
        print(
            f"::error::windows_exclusions.{args.suite}[{id_}] needs a reason starting "
            f"with {' or '.join(PREFIXES)}"
        )
    return None if malformed else exclusions


def _ids(args: argparse.Namespace) -> int:
    exclusions = _exclusions(args)
    if exclusions is None:
        return 1
    for id_ in sorted(exclusions):
        print(id_)
    return 0


def _report(args: argparse.Namespace) -> int:
    exclusions = _exclusions(args)
    if exclusions is None:
        return 1
    # Scenarios and benchmarks run in separate jobs, so each reports only its own IDs.
    exclusions = {
        id_: reason for id_, reason in exclusions.items() if id_.startswith(args.prefix)
    }
    if not exclusions:
        return 0
    invalid = False
    missing = set(exclusions)
    for name in ("scenarios.json", "perf.json"):
        path = Path(args.results) / name
        if not path.exists():
            continue
        try:
            rows = json.loads(path.read_text(encoding="utf-8")).get("scenarios")
            if not isinstance(rows, list) or not all(
                isinstance(row, dict) and isinstance(row.get("id"), str)
                and row["id"] and row.get("status") in ("pass", "fail", "error", "skip")
                for row in rows
            ):
                raise ValueError("invalid scenario rows")
        except (OSError, ValueError, AttributeError):
            print(f"::error::{path.name} is unreadable or has malformed scenario rows")
            invalid = True
            continue
        for row in rows:
            id_ = str(row.get("id"))
            missing.discard(id_)
            if id_ in exclusions and row.get("status") == "pass":
                print(
                    f"::warning::{id_} passes on Windows; remove it from "
                    f"windows_exclusions.{args.suite}"
                )
    for id_ in sorted(missing):
        print(f"::error::No informational Windows result for {id_}")
    return int(invalid or bool(missing))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--suite", default="nightly")
    parser.add_argument("--policy", type=Path, default=POLICY_PATH)
    commands = parser.add_subparsers(dest="command")
    report = commands.add_parser("report")
    report.add_argument("--results", required=True)
    report.add_argument("--prefix", default="", help="report only IDs starting with this")
    report.set_defaults(run=_report)
    args = parser.parse_args(argv)
    return int(getattr(args, "run", _ids)(args))


if __name__ == "__main__":
    raise SystemExit(main())
