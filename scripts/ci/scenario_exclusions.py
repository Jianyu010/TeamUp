"""Print a suite's excluded scenario IDs (docs/ci/contract.md).

    python -E -s -m scripts.ci.scenario_exclusions --suite nightly

Reads the suite's ``windows_exclusions`` object from the policy file and prints
one ID per line, so a workflow can pass them to the runner as
``TEAMUP_SCENARIO_EXCLUDE``. An entry whose reason does not start with
``covered-by:`` or ``no-equivalent:`` is an error. Standard library only.
"""

from __future__ import annotations

import argparse
from pathlib import Path

from scripts.ci import results
from scripts.ci.gate import POLICY_PATH

# The same rationale the pull request list uses (scripts/ci/windows_pytest.py).
PREFIXES = ("covered-by:", "no-equivalent:")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--suite", default="nightly")
    parser.add_argument("--policy", type=Path, default=POLICY_PATH)
    args = parser.parse_args(argv)
    exclusions = results.windows_exclusions(args.suite, args.policy)
    if not isinstance(exclusions, dict):
        print(f"::error::windows_exclusions.{args.suite} must be an object of ID to reason")
        return 1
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
    if malformed:
        return 1
    for id_ in sorted(exclusions):
        print(id_)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
