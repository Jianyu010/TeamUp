"""Which test jobs come close to their own time limit (docs/ci/README.md, "Job time limits").

    python3 -m scripts.ci.job_limits [--date YYYY-MM-DD]   # default: yesterday, UTC

Compares a sample of the day's runs with each job's ``timeout-minutes`` in the workflow files and
warns from ``WARN_PERCENT`` on. A report only: it never fails a run and nothing reads its result.
What was not read or not understood is said, never shown as fine.
"""

from __future__ import annotations

import argparse
import datetime as dt
import http.client
import os
import re
import sys
import time
import urllib.error
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from scripts.ci.gate import API, BudgetSpent, GitHub

FOLDER = Path(__file__).resolve().parents[2] / ".github/workflows"
# The ones that run tests; `pr.yml` last, so that its many runs cannot use up the time of the others.
WORKFLOWS = ("nightly.yml", "weekly.yml", "pr.yml")
WARN_PERCENT = 70
DEFAULT_LIMIT = 360  # minutes; GitHub's limit for a job without `timeout-minutes`
TITLE = "title=Job time limits"
SAMPLE = 50  # runs read per workflow, one call each
MIN_QUOTA = 500  # calls left this hour below which the merge gate needs them more
BUDGET_S = 240.0
FAILED = (BudgetSpent, OSError, ValueError, http.client.HTTPException)


def read_limits(text: str) -> dict[str, int | None]:
    """Minutes by job name; None when the limit is not understood, ValueError for the whole file.

    A matrix or computed name is not understood either: GitHub shows another name than the file,
    so the job is not found here and its limit is unknown.
    """
    limits: dict[str, int | None] = {}
    section = re.split(r"(?m)^jobs:[ ]*(?:#.*)?$", text)
    if len(section) != 2:
        raise ValueError("no plain `jobs:` section")
    jobs = re.split(r"(?m)^[^\s#]", section[1])[0]  # up to the next top-level key
    before, *parts = re.split(r"""(?m)^  (["']?)([\w-]+)\1:[ ]*(?:#.*)?$""", jobs)
    # A job line that is not understood would hand its limit to the job above it.
    if not parts or re.search(r"(?m)^ {1,3}[^\s#]", "\n".join([before, *parts[2::3]])):
        raise ValueError("a job line is not understood")
    for key, body in zip(parts[1::3], parts[2::3], strict=True):
        shown = re.search(r"""(?m)^    name: (["']?)(.+?)\1[ ]*(?: #.*)?$""", body)
        name = shown[2] if shown else key
        own = re.search(r"(?m)^    timeout-minutes: (\d+)[ ]*(?:#.*)?$", body)
        limit = int(own[1]) if own else None
        # Six hours only for a job that surely sets no limit: no such property, and no property
        # that is quoted or merged in (`<<`). Steps and their scripts are deeper.
        if re.search(r"(?m)^    runs-on:", body) and not re.search(
            r"(?m)^    (?:timeout-minutes|[^\s\w#-])", body
        ):
            limit = DEFAULT_LIMIT
        limits[name] = limit if limits.get(name, limit) == limit else None
    return limits


@dataclass
class Row:
    """One job of one workflow over the runs that were read."""

    workflow: str
    name: str
    limit: int | None
    longest: int = -1  # seconds
    url: str = ""
    at_limit: bool = False
    unknown: bool = False
    read: int = 0
    runs: int = 0
    note: str = ""  # why nothing is known of the whole workflow

    @property
    def percent(self) -> float:
        """Cut, not rounded, to one decimal: 69.98 must not read as 70."""
        return self.longest * 1000 // (self.limit * 60) / 10 if self.limit else 0.0

    @property
    def status(self) -> str:
        if self.note:
            return "unknown"
        if self.limit is None:
            return "unknown limit"
        if self.at_limit:
            return "cancelled at its limit"
        if self.percent >= WARN_PERCENT:
            return f"{WARN_PERCENT}% or more"
        if self.longest < 0:
            return "unknown"
        if self.unknown or self.read < self.runs:
            return "highest seen"
        return f"under {WARN_PERCENT}%"

    @property
    def seen(self) -> str:
        shown = "no time" if self.longest < 0 else f"{self.longest} s"
        if self.limit:
            shown += f" of {self.limit * 60} s"
            shown += f" ({self.percent}%)" if self.longest >= 0 else ""
        return shown

    @property
    def sampled(self) -> str:
        return self.note or f"read {self.read} of {self.runs} runs"


def _seconds(start: Any, end: Any) -> int | None:
    try:
        span = dt.datetime.fromisoformat(end) - dt.datetime.fromisoformat(start)
    except (TypeError, ValueError):
        return None
    return int(span.total_seconds()) if span.total_seconds() >= 0 else None


def add(row: Row, job: dict[str, Any]) -> None:
    seconds = _seconds(job.get("started_at"), job.get("completed_at"))
    if job.get("status") != "completed" or seconds is None:
        row.unknown = True
        return
    if seconds > row.longest:
        row.longest, row.url = seconds, str(job.get("html_url") or "")
    # GitHub reports a job that ran out of time as `cancelled` and gives no reason here.
    if job.get("conclusion") in ("cancelled", "timed_out"):
        row.at_limit |= row.limit is not None and seconds >= row.limit * 60
        row.unknown = True  # nobody knows how long it would have run


def sample(runs: list[dict[str, Any]], minutes: int) -> list[dict[str, Any]]:
    """Re-runs, then the runs whose wall time is nearest to the longest job limit.

    A much shorter run ended early and a much longer one mostly waited for runners: the longest
    runs of 2026-12-24 missed the slowest jobs (#840).
    """

    def order(run: dict[str, Any]) -> tuple[bool, float]:
        wall = _seconds(run.get("run_started_at"), run.get("updated_at")) or 0
        return run.get("run_attempt") == 1, abs(wall - minutes * 60)

    return sorted(runs, key=order)[:SAMPLE]


def _stop_if_refused(gh: GitHub, exc: BaseException) -> None:
    if isinstance(exc, urllib.error.HTTPError) and exc.code in (403, 429):
        gh.deadline = 0.0  # every later call ends as BudgetSpent, without a request


def collect(gh: GitHub, day: dt.date, folder: Path = FOLDER) -> list[Row]:
    """Every job of the sampled runs created on ``day``, worst first."""
    rows: dict[tuple[str, str], Row] = {}
    for file in WORKFLOWS:
        whole = Row(file, "all jobs", None)
        try:
            limits = read_limits((folder / file).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            whole.note = "workflow file not understood"
            rows[file, ""] = whole
            continue
        try:
            runs = gh.pages(
                f"/actions/workflows/{file}/runs?created={day}", key="workflow_runs"
            )
        except FAILED as exc:
            _stop_if_refused(gh, exc)
            whole.note = "run list not read"
            rows[file, ""] = whole
            continue
        read = 0
        longest = max((n for n in limits.values() if n), default=DEFAULT_LIMIT)
        for run in sample(runs, longest):
            try:
                # Every attempt: a re-run must not hide a job that ran out of time.
                jobs = gh.pages(
                    f"/actions/runs/{run['id']}/jobs?filter=all", key="jobs"
                )
            except FAILED as exc:
                _stop_if_refused(gh, exc)
                continue
            read += 1
            for job in jobs:
                if job.get("conclusion") == "skipped" or (
                    job.get("conclusion") == "cancelled" and not job.get("steps")
                ):
                    continue  # it never started
                name = str(job.get("name"))
                row = rows.setdefault((file, name), Row(file, name, limits.get(name)))
                add(row, job)
        if runs and not read:
            whole.note = f"read 0 of {len(runs)} runs"
            rows[file, ""] = whole
        for (owner, _), row in rows.items():
            if owner == file:
                row.read, row.runs = read, len(runs)
    return sorted(rows.values(), key=lambda r: (not r.at_limit, -r.percent, r.name))


def _plain(name: str) -> str:
    """A pull request chooses its job names: no commands, links, images or markup from them."""
    return re.sub(r"[^\w ·().,-]", "?", name)[:100]


def summary(rows: list[Row], day: dt.date) -> str:
    text = (
        f"## Job time limits, {day} (UTC)\n\nLongest time seen of each test job against its own "
        "`timeout-minutes`. A workflow without a row had no job that ran.\n\n"
        "| Workflow | Job | Longest | Status | Runs |\n| --- | --- | --- | --- | --- |\n"
    )
    for row in rows:
        seen = f"[{row.seen}]({row.url})" if row.url else row.seen
        text += f"| {row.workflow} | `{_plain(row.name)}` | {seen} | {row.status} "
        text += f"| {row.sampled} |\n"
    return text


def commands(rows: list[Row]) -> list[str]:
    """One warning per job near its limit, and one notice when something is unknown."""
    lines = [
        f"warning {TITLE}::{_plain(row.name)} in {row.workflow}: {row.seen}, "
        f"{row.status}, {row.sampled}"
        for row in rows
        if row.percent >= WARN_PERCENT
    ]
    if unknown := sum(row.status.startswith("unknown") for row in rows):
        notes = [f"; {row.workflow}: {row.note}" for row in rows if row.note]
        lines.append(f"notice {TITLE}::{unknown} rows are unknown{''.join(notes)}")
    return ["::" + line.replace("%", "%25") for line in lines]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="job_limits")
    parser.add_argument("--date", type=dt.date.fromisoformat, help="default: yesterday")
    day = parser.parse_args(argv).date
    day = day or dt.datetime.now(dt.UTC).date() - dt.timedelta(days=1)
    try:
        gh = GitHub(os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_TOKEN"])
        gh.deadline = time.monotonic() + BUDGET_S
        left = gh.call("GET", f"{API}/rate_limit")["resources"]["core"]["remaining"]
        if left < MIN_QUOTA:
            print(f"::notice {TITLE}::skipped, {left} API calls left")
            return 0
        rows = collect(gh, day)
        if path := os.environ.get("GITHUB_STEP_SUMMARY"):
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(summary(rows, day))
        # Only commands go to the log: the runner reads `##[...]` anywhere in a line.
        print("\n".join(commands(rows)))
    except Exception as exc:  # noqa: BLE001 - a report never fails the run it is part of
        print(f"::warning {TITLE}::no report: {type(exc).__name__}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
