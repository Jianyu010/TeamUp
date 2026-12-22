"""Windows scenario exclusions for the scheduled suites (docs/ci/contract.md).

    uv run --no-sync python -m scripts.ci.windows_scenarios deselect
    uv run --no-sync python -m scripts.ci.windows_scenarios excluded-nodes
    uv run --no-sync python -m scripts.ci.windows_scenarios report-excluded --results PATH

``deselect`` prints one ``--deselect=<node id>`` per node of every scenario ID
listed in the suite's ``windows_exclusions`` object. It fails when a listed ID
is not collected, when its reason lacks a ``covered-by:`` or ``no-equivalent:``
prefix, or when the collection itself fails, so a stale entry cannot rot
silently. ``excluded-nodes`` prints the same node ids for the informational run
of the excluded set. ``report-excluded`` warns about a listed scenario that
passed in that run, so its entry can be removed.

The policy stays in ``.github/ci/policy.json`` and the tests stay unaware of it:
the node ids come from a collection pass with ``scripts.ci.scenario_ids``.
Options go after the subcommand. Standard library only.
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

from scripts.ci import results, windows_pytest
from scripts.ci.gate import POLICY_PATH

PREFIXES = windows_pytest.PREFIXES


def listed(policy: Path, suite: str) -> dict[str, Any]:
    exclusions = results.windows_exclusions(suite, policy)
    return exclusions if isinstance(exclusions, dict) else {}


def malformed(exclusions: dict[str, Any]) -> list[str]:
    return sorted(
        id_
        for id_, reason in exclusions.items()
        if not (isinstance(reason, str) and reason.startswith(PREFIXES))
    )


def collect(paths: list[str], marker: str) -> dict[str, list[str]]:
    """Scenario ID to node ids, from a collection pass over the same selection."""
    with tempfile.TemporaryDirectory(prefix="tu-ids-") as directory:
        ids_file = Path(directory) / "ids.json"
        command = [
            sys.executable,
            "-m",
            "pytest",
            "--collect-only",
            "-q",
            "-p",
            "no:cacheprovider",
            "-p",
            "scripts.ci.scenario_ids",
            f"--scenario-ids-file={ids_file}",
            "-m",
            marker,
            *paths,
        ]
        completed = subprocess.run(
            command, check=False, capture_output=True, text=True, env=os.environ
        )
        # 5 is pytest's "nothing collected", which the caller reports as a stale entry.
        if completed.returncode not in (0, 5):
            raise RuntimeError(
                "collecting the scenario ids failed:\n"
                + completed.stdout[-2000:]
                + completed.stderr[-2000:]
            )
        if not ids_file.exists():
            return {}
        rows = json.loads(ids_file.read_text(encoding="utf-8"))
    by_id: dict[str, list[str]] = {}
    for row in rows:
        by_id.setdefault(str(row["id"]), []).append(str(row["nodeid"]))
    return by_id


def nodes_for(
    exclusions: dict[str, Any], by_id: dict[str, list[str]]
) -> tuple[list[str], list[str]]:
    """The node ids of every listed ID, and the listed IDs that were not collected."""
    nodes: list[str] = []
    stale: list[str] = []
    for id_ in sorted(exclusions):
        found = by_id.get(id_)
        if not found:
            stale.append(id_)
            continue
        nodes.extend(sorted(found))
    return nodes, stale


def _prepared(args: argparse.Namespace) -> tuple[dict[str, Any], dict[str, list[str]]] | int:
    exclusions = listed(args.policy, args.suite)
    bad = malformed(exclusions)
    if bad:
        for id_ in bad:
            print(
                f"::error::windows_exclusions.{args.suite}[{id_}] needs a reason starting "
                f"with {' or '.join(PREFIXES)}"
            )
        return 1
    if not exclusions:
        return exclusions, {}
    paths = args.path or [f"tests/scenarios/{args.suite}"]
    try:
        by_id = collect(paths, args.marker)
    except RuntimeError as error:
        print(f"::error::{error}")
        return 1
    return exclusions, by_id


def _deselect(args: argparse.Namespace) -> int:
    prepared = _prepared(args)
    if isinstance(prepared, int):
        return prepared
    exclusions, by_id = prepared
    nodes, stale = nodes_for(exclusions, by_id)
    for id_ in stale:
        print(
            f"::error::Listed scenario {id_} was not collected on this platform; "
            f"remove it from windows_exclusions.{args.suite}"
        )
    if stale:
        return 1
    for node in nodes:
        print(f"--deselect={node}")
    return 0


def _excluded_nodes(args: argparse.Namespace) -> int:
    prepared = _prepared(args)
    if isinstance(prepared, int):
        return prepared
    exclusions, by_id = prepared
    nodes, stale = nodes_for(exclusions, by_id)
    for id_ in stale:
        print(f"::error::Listed scenario {id_} was not collected on this platform")
    if stale:
        return 1
    for node in nodes:
        print(node)
    return 0


def _report_excluded(args: argparse.Namespace) -> int:
    exclusions = listed(args.policy, args.suite)
    try:
        document = json.loads(Path(args.results).read_text(encoding="utf-8"))
        rows = document.get("scenarios") or []
    except (OSError, ValueError, AttributeError):
        print(f"::error::{args.results} was not produced or is unreadable")
        return 1
    for row in rows:
        id_ = str(row.get("id"))
        if id_ in exclusions and row.get("status") == "pass":
            print(
                f"::warning::{id_} passes on Windows; remove it from "
                f"windows_exclusions.{args.suite}"
            )
    return 0


def main(argv: list[str] | None = None) -> int:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--suite", default="nightly")
    common.add_argument("--policy", type=Path, default=POLICY_PATH)
    common.add_argument("--path", action="append", default=[])
    common.add_argument("--marker", default="not macos")
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("deselect", parents=[common]).set_defaults(run=_deselect)
    commands.add_parser("excluded-nodes", parents=[common]).set_defaults(run=_excluded_nodes)
    report = commands.add_parser("report-excluded", parents=[common])
    report.add_argument("--results", required=True)
    report.set_defaults(run=_report_excluded)
    args = parser.parse_args(argv)
    return int(args.run(args))


if __name__ == "__main__":
    raise SystemExit(main())
