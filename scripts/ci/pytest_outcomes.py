"""Pytest outcome files for Windows coverage (docs/ci/contract.md, "Pull request Windows coverage").

    python -m pytest -p scripts.ci.pytest_outcomes --outcomes-file results/server.jsonl tests/server

Writes one JSON line per test phase: ``{"nodeid", "when", "outcome"}``. ``results`` reads
one or more such files back as one result per node ID. Standard library only.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from pathlib import Path
from typing import Any

# Worst first. A node's result is the worst of its phases.
ORDER = ("error", "fail", "skip", "pass")
# A node ID that names a runtime temporary directory can never match across platforms.
# Literal paths a test passes as parameters are the same everywhere, so they are allowed.
PLATFORM_PATH = re.compile(
    r"(?i)(?:pytest-of-|tu-ci-tests|/var/folders/|/private/var/|\\appdata\\local\\temp\\|"
    r"[\\/]_temp[\\/]|/tmp/tmp)"
)


def pytest_addoption(parser: Any) -> None:
    parser.addoption(
        "--outcomes-file",
        default=None,
        help="Write one JSON line per test phase to this file (scripts/ci/pytest_outcomes.py).",
    )


class _Writer:
    def __init__(self, path: str) -> None:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._handle = open(path, "w", encoding="utf-8")  # noqa: SIM115 - closed in unconfigure

    def pytest_runtest_logreport(self, report: Any) -> None:
        row = {
            "nodeid": report.nodeid,
            "when": report.when,
            "outcome": phase_outcome(report.when, report.outcome),
        }
        self._handle.write(json.dumps(row, ensure_ascii=False) + "\n")
        self._handle.flush()

    def close(self) -> None:
        self._handle.close()


def pytest_configure(config: Any) -> None:
    path = config.getoption("--outcomes-file")
    if path:
        config.pluginmanager.register(_Writer(path), "teamup-outcomes-writer")


def pytest_unconfigure(config: Any) -> None:
    writer = config.pluginmanager.get_plugin("teamup-outcomes-writer")
    if writer is not None:
        writer.close()


def phase_outcome(when: str, outcome: str) -> str:
    """One phase's result from a report's ``passed``, ``failed`` or ``skipped``.

    An expected failure is reported as skipped, a strict unexpected pass as failed in
    ``call``, and a non-strict unexpected pass as passed.
    """
    if outcome == "skipped":
        return "skip"
    if outcome == "failed":
        return "error" if when == "setup" else "fail"
    return "pass"


def node_results(phases: Iterable[dict[str, Any]]) -> dict[str, str]:
    """One result per node ID: the worst phase, and ``error`` for a passed setup with no call."""
    seen: dict[str, dict[str, str]] = {}
    for row in phases:
        node = str(row["nodeid"])
        seen.setdefault(node, {})
        when, outcome = str(row["when"]), str(row["outcome"])
        old = seen[node].get(when)
        if old is None or ORDER.index(outcome) < ORDER.index(old):
            seen[node][when] = outcome
    results: dict[str, str] = {}
    for node, by_phase in seen.items():
        worst = min(by_phase.values(), key=ORDER.index)
        if worst == "pass" and "call" not in by_phase:
            worst = "error"
        results[node] = worst
    return results


def read(paths: Iterable[Path]) -> dict[str, str]:
    """Results from outcome files, merged by node ID with the worst result winning.

    Raises ``ValueError`` for a missing or unreadable file.
    """
    phases: list[dict[str, Any]] = []
    for path in paths:
        try:
            text = Path(path).read_text(encoding="utf-8")
        except OSError as exc:
            raise ValueError(f"{path}: {exc.strerror or exc}") from exc
        for number, line in enumerate(text.splitlines(), 1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
                if not {"nodeid", "when", "outcome"} <= row.keys() or row["outcome"] not in ORDER:
                    raise ValueError("unexpected fields")
            except (ValueError, AttributeError) as exc:
                raise ValueError(f"{path}:{number}: unreadable outcome line") from exc
            phases.append(row)
    return node_results(phases)


def merge(*results: dict[str, str]) -> dict[str, str]:
    """Several result maps as one, with the worst result for each node winning."""
    merged: dict[str, str] = {}
    for result in results:
        for node, outcome in result.items():
            old = merged.get(node)
            if old is None or ORDER.index(outcome) < ORDER.index(old):
                merged[node] = outcome
    return merged


def platform_specific(nodes: Iterable[str]) -> list[str]:
    """Node IDs that contain a temporary or drive path."""
    return sorted(node for node in nodes if PLATFORM_PATH.search(node))
