"""Unit tests for scripts/ci/ci_stats.py."""

from __future__ import annotations

import datetime as dt
from typing import Any

from scripts.ci import ci_stats


class _FakeGitHub:
    def __init__(
        self,
        *,
        runs: list[dict[str, Any]],
        merged_prs: list[dict[str, Any]] | None = None,
        freeze_issues: list[dict[str, Any]] | None = None,
    ) -> None:
        self.repo = "acme/teamup"
        self._runs = runs
        self._merged_prs = merged_prs or []
        self._freeze_issues = freeze_issues or []
        self.calls: list[tuple[str, str]] = []

    def pages(
        self, path: str, *, key: str | None = None, limit: int = 10
    ) -> list[dict[str, Any]]:
        self.calls.append(("PAGES", path))
        if path.startswith("/actions/runs"):
            return list(self._runs)
        if path.startswith("/issues"):
            return list(self._freeze_issues)
        raise AssertionError(f"unexpected pages path: {path}")

    def call(self, method: str, url: str) -> dict[str, Any]:
        self.calls.append((method, url))
        if "/search/issues?" in url:
            return {
                "total_count": len(self._merged_prs),
                "items": list(self._merged_prs),
            }
        raise AssertionError(f"unexpected call: {method} {url}")


def test_tally_matches_opencode_review_dynamic_run_name_by_path() -> None:
    runs = [
        {
            "name": "OpenCode review of #148 at 4873e6ad0e9ef5b0fdaad954d5ba1a7c4e99947a",
            "path": ".github/workflows/opencode-review.yml",
            "event": "workflow_dispatch",
            "status": "completed",
            "conclusion": "success",
            "run_attempt": 1,
        },
        {
            "name": "OpenCode review of #142 at 70efc6aeeec80e2a3879581bc4e4914610d99167",
            "path": ".github/workflows/opencode-review.yml",
            "event": "workflow_dispatch",
            "status": "completed",
            "conclusion": "failure",
            "run_attempt": 1,
        },
        {
            "name": "OpenCode review of #142 at b202f7e6c05bc0ed395ffbc9f0e387982d5796bb",
            "path": ".github/workflows/opencode-review.yml",
            "event": "workflow_dispatch",
            "status": "completed",
            "conclusion": "cancelled",
            "run_attempt": 1,
        },
    ]

    names, paths, event = ci_stats.SERIES["review"]
    result = ci_stats.tally(runs, names, event, paths=paths)

    assert result == {
        "runs": 3,
        "success": 1,
        "failure": 1,
        "no_verdict": 1,
        "first_attempt_success": 1,
        "pass_rate": 50.0,
    }


def test_collect_tallies_review_runs_and_merged_prs() -> None:
    gh = _FakeGitHub(
        runs=[
            {
                "name": "OpenCode review of #138 at bcecc9d6e601c94ac3de470f5fa474bdfb0f6728",
                "path": ".github/workflows/opencode-review.yml",
                "event": "workflow_dispatch",
                "status": "completed",
                "conclusion": "success",
                "run_attempt": 1,
            },
            {
                "name": "CI",
                "path": ".github/workflows/pr.yml",
                "event": "pull_request",
                "status": "completed",
                "conclusion": "success",
                "run_attempt": 1,
            },
            {
                "name": "CI",
                "path": ".github/workflows/pr.yml",
                "event": "push",
                "status": "completed",
                "conclusion": "success",
                "run_attempt": 1,
            },
        ],
        merged_prs=[
            {
                "created_at": "2026-11-28T10:00:00Z",
                "closed_at": "2026-11-28T12:00:00Z",
            },
            {
                "created_at": "2026-11-28T10:00:00Z",
                "closed_at": "2026-11-28T14:00:00Z",
            },
        ],
        freeze_issues=[
            {"number": 99},
            {"number": 100, "pull_request": {"url": "https://example.test/pr/100"}},
        ],
    )

    line = ci_stats.collect(gh, dt.date(2026, 11, 28), "ci/freeze")

    assert line["date"] == "2026-11-28"
    assert line["review"] == {
        "runs": 1,
        "success": 1,
        "failure": 0,
        "no_verdict": 0,
        "first_attempt_success": 1,
        "pass_rate": 100.0,
    }
    assert line["pr_checks"]["success"] == 1
    assert line["main_checks"]["success"] == 1
    assert line["prs_merged"] == 2
    assert line["median_hours_to_merge"] == 3.0
    assert line["freeze_open"] == 1


def test_tally_falls_back_to_legacy_workflow_name() -> None:
    runs = [
        {
            "name": "OpenCode Review",
            "event": "workflow_dispatch",
            "status": "completed",
            "conclusion": "success",
            "run_attempt": 1,
        }
    ]
    names, paths, event = ci_stats.SERIES["review"]
    assert ci_stats.tally(runs, names, event, paths=paths)["success"] == 1
