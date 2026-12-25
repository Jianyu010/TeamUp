"""Which CI jobs come close to their own time limit (docs/ci/README.md, "Job time limits").

    python3 -m scripts.ci.job_limits [--date YYYY-MM-DD]   # default: yesterday, UTC

Compares how long each job ran with its own ``timeout-minutes`` and warns from ``WARN_PERCENT`` on.
A job that runs out of time reports as cancelled, which looks like a flaky check, so the warning has
to come before that. It is a report: it never fails a run and nothing reads its result.

The limits come from the workflow files next to this script (main's, on the dashboard), so there is
no second list. What cannot be read is reported as unknown, never as fine. Standard library only;
read-only with the workflow token.
"""

from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import os
import re
import sys
import time
import urllib.error
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from scripts.ci.gate import BudgetSpent, GitHub

WORKFLOWS = Path(__file__).resolve().parents[2] / ".github/workflows"
WARN_PERCENT = 70
DEFAULT_LIMIT_MINUTES = 360.0  # GitHub's limit for a job without `timeout-minutes`
# The workflow token has 1,000 calls an hour for the whole repository, and the merge gate needs
# most of them: this report stops early and says what it did not read.
MAX_CALLS = 400
BUDGET_S = 240.0
MAX_RUNS = 1000  # GitHub lists no more runs than this for one query
MAX_WARNINGS = 10  # GitHub shows no more annotations than this for one step

_KEY = re.compile(r"""(["']?)([\w-]+)\1\s*:(?:\s+(.*))?$""")
_EXPRESSION = re.compile(r"\$\{\{.*?\}\}")


class Unreadable(ValueError):
    """A workflow file is laid out in a way this reader does not know."""


@dataclass(frozen=True)
class Job:
    """One job of a workflow file; ``limit`` is in minutes, None when it cannot be read."""

    literal: str | None  # the display name, when it is fixed
    pattern: re.Pattern[str] | None  # what GitHub may call its matrix or called jobs
    limit: float | None


def _scalar(value: str) -> str | None:
    """A plain or quoted one-line YAML scalar without its comment; None for anything else."""
    value = value.strip()
    if value[:1] == '"':
        found = re.match(r'("(?:[^"\\]|\\.)*")\s*(?:#.*)?$', value)
        try:
            return str(json.loads(found[1])) if found else None
        except ValueError:
            return None
    if value[:1] == "'":
        found = re.match(r"'((?:[^']|'')*)'\s*(?:#.*)?$", value)
        return found[1].replace("''", "'") if found else None
    value = re.split(r"(?:^|\s)#", value, maxsplit=1)[0].strip()
    return None if not value or value[0] in "|>&*!{[" else value


def _job(name: str, keys: dict[str, str], understood: bool) -> Job:
    if "name" in keys:
        shown = _scalar(keys["name"])
    else:
        shown = name
    limit: float | None = None
    if understood and "runs-on" in keys and "timeout-minutes" not in keys:
        limit = DEFAULT_LIMIT_MINUTES
    elif understood and "runs-on" in keys:
        text = _scalar(keys["timeout-minutes"]) or ""
        if re.fullmatch(r"\d+(\.\d+)?", text) and float(text) > 0:
            limit = float(text)
    if shown is None:
        return Job(None, None, limit)
    fixed = _EXPRESSION.sub("\0", shown)
    pattern = ".*".join(re.escape(part) for part in fixed.split("\0"))
    if "uses" in keys:  # a called workflow: its own file holds the limits
        return Job(None, re.compile(pattern + r" / .*", re.DOTALL), None)
    if "\0" in fixed:
        return Job(None, re.compile(pattern, re.DOTALL), limit)
    matrix = re.compile(pattern + r" \(.*\)", re.DOTALL) if "strategy" in keys else None
    return Job(shown, matrix, limit)


def read_jobs(text: str) -> list[Job]:
    """The jobs of a workflow file with their own limits; a step's limit is not one.

    Reads the layout every workflow here has (jobs indented by two spaces, their keys by four) and
    refuses another one, because a limit it overlooked would count as GitHub's six hours.
    """
    jobs: list[Job] = []
    name: str | None = None
    keys: dict[str, str] = {}
    understood = inside = False
    for line in text.splitlines():
        body = line.strip()
        if not body or body.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip(" "))
        if indent == 0:
            if inside and name is not None:
                jobs.append(_job(name, keys, understood))
            name = None
            inside = re.match(r"""(["']?)jobs\1\s*:\s*(#.*)?$""", body) is not None
            continue
        if not inside:
            continue
        found = _KEY.match(body)
        if indent == 2:
            if name is not None:
                jobs.append(_job(name, keys, understood))
            if found is None or re.sub(r"^#.*", "", found[3] or ""):
                raise Unreadable(f"job line {body[:60]!r}")
            name, keys, understood = found[2], {}, True
        elif name is None or indent == 3:
            raise Unreadable(f"line {body[:60]!r}")
        elif indent == 4 and not body.startswith("- "):
            if found is None:
                understood = False
            else:
                keys[found[2]] = found[3] or ""
    if inside and name is not None:
        jobs.append(_job(name, keys, understood))
    if not jobs:
        raise Unreadable("no jobs")
    return jobs


def limit_of(jobs: list[Job], name: str) -> float | None:
    """The limit in minutes of the job GitHub shows as ``name``; None when it is not certain."""
    mine = [job for job in jobs if job.literal == name] or [
        job for job in jobs if job.pattern and job.pattern.fullmatch(name)
    ]
    limits = {job.limit for job in mine}
    return limits.pop() if len(limits) == 1 else None


@dataclass
class Row:
    """One job of one workflow over the day."""

    workflow: str
    name: str
    limit: float | None
    measured: int = 0
    near: int = 0
    stopped: int = 0
    unknown: int = 0
    longest: int = -1  # seconds
    url: str = ""

    @property
    def status(self) -> str:
        if self.stopped:
            return "cancelled at its limit"
        if self.near:
            return f"{WARN_PERCENT}% or more"
        if not self.measured:
            return "unknown"
        if self.unknown:
            total = self.measured + self.unknown
            return (
                f"under {WARN_PERCENT}% in {self.measured} of {total}, others unknown"
            )
        return f"under {WARN_PERCENT}%"

    @property
    def share(self) -> float | None:
        """Percent of the limit, cut (not rounded) to one decimal: 69.98 must not read as 70."""
        if self.limit is None or self.longest < 0:
            return None
        return int(self.longest * 1000 / (self.limit * 60)) / 10


@dataclass
class Report:
    day: dt.date
    rows: dict[tuple[str, str], Row] = field(default_factory=dict)
    gaps: list[str] = field(default_factory=list)  # what is unknown beyond a single job
    read: int = 0
    short: int = 0


def _seconds(start: Any, end: Any) -> int | None:
    """Whole seconds between two GitHub times; None when one is missing or they are reversed."""
    try:
        span = dt.datetime.fromisoformat(end) - dt.datetime.fromisoformat(start)
    except (TypeError, ValueError):
        return None
    return int(span.total_seconds()) if span.total_seconds() >= 0 else None


def _near(seconds: int, limit: float) -> bool:
    return seconds * 100 >= WARN_PERCENT * limit * 60


def _too_short(run: dict[str, Any], jobs: list[Job]) -> bool:
    """Whether the whole run ended before any of its jobs could come near a limit.

    A run is at least as long as its longest job, so its jobs need no call. Only a first attempt:
    the times of a re-run cover its last attempt alone.
    """
    limits = [job.limit for job in jobs]
    known = [limit for limit in limits if limit is not None]
    wall = _seconds(run.get("run_started_at"), run.get("updated_at"))
    return (
        run.get("status") == "completed"
        and run.get("run_attempt") == 1
        and wall is not None
        and len(known) == len(limits)
        and not _near(wall, min(known))
    )


def add(row: Row, job: dict[str, Any]) -> None:
    """Count one execution of the row's job."""
    conclusion = job.get("conclusion")
    if conclusion == "skipped" or (
        conclusion == "cancelled" and not job.get("runner_id") and not job.get("steps")
    ):
        return  # no runner ever took it
    seconds = _seconds(job.get("started_at"), job.get("completed_at"))
    if job.get("status") != "completed" or seconds is None:
        row.unknown += 1
        return
    if seconds > row.longest:
        row.longest, row.url = seconds, str(job.get("html_url") or "")
    if row.limit is None:
        row.unknown += 1
        return
    near = _near(seconds, row.limit)
    if conclusion == "cancelled" and not near:
        row.unknown += (
            1  # cut short from outside: nobody knows how long it would have run
        )
        return
    row.measured += 1
    row.near += near
    # GitHub reports a job that ran out of time as `cancelled`. The job data gives no reason, so a
    # job that something else cancelled at that moment counts too; its page tells them apart.
    row.stopped += conclusion == "timed_out" or (
        conclusion == "cancelled" and seconds >= row.limit * 60
    )


def _runs(
    gh: GitHub, report: Report, file: Path, jobs: list[Job]
) -> list[dict[str, Any]]:
    """The day's runs of one workflow whose jobs have to be read, longest run first."""
    try:
        runs = gh.pages(
            f"/actions/workflows/{file.name}/runs?created={report.day.isoformat()}",
            key="workflow_runs",
            limit=MAX_RUNS // 100,
        )
    except (BudgetSpent, OSError, ValueError) as exc:
        report.gaps.append(f"{file.name}: runs not listed ({type(exc).__name__})")
        return []
    if len(runs) >= MAX_RUNS:
        report.gaps.append(f"{file.name}: only the newest {MAX_RUNS} runs listed")
    wanted = [run for run in runs if not (jobs and _too_short(run, jobs))]
    report.short += len(runs) - len(wanted)
    return sorted(
        wanted,
        key=lambda r: _seconds(r.get("run_started_at"), r.get("updated_at")) or 0,
        reverse=True,
    )


def _read(
    gh: GitHub, report: Report, file: str, jobs: list[Job], run: dict[str, Any]
) -> None:
    """Add every job of every attempt of ``run``: a re-run must not hide a job that was stopped."""
    found = gh.pages(f"/actions/runs/{run['id']}/jobs?filter=all", key="jobs", limit=10)
    report.read += 1
    seen = set()
    for job in found:
        name = str(job.get("name") or "")
        times = (name, job.get("started_at"), job.get("completed_at"))
        # A re-run of the failed jobs lists the others again with their old times.
        if job.get("completed_at") and times in seen:
            continue
        seen.add(times)
        row = report.rows.setdefault(
            (file, name), Row(file, name, limit_of(jobs, name))
        )
        add(row, job)


def collect(gh: GitHub, day: dt.date, folder: Path = WORKFLOWS) -> Report:
    """Every job of the runs created on ``day``, against the limits in ``folder``."""
    report = Report(day)
    files = sorted([*folder.glob("*.yml"), *folder.glob("*.yaml")])
    if not files:
        report.gaps.append("no workflow file found, so no limit is known")
    queue = []
    for file in files:
        jobs: list[Job] = []
        try:
            jobs = read_jobs(file.read_text(encoding="utf-8"))
        except (Unreadable, OSError, UnicodeDecodeError) as exc:
            report.gaps.append(f"{file.name}: limits not readable ({exc})")
        for rank, run in enumerate(_runs(gh, report, file, jobs)):
            queue.append((rank, file.name, jobs, run))
    # In turns, so that a workflow with many runs cannot use up the calls of the others.
    queue.sort(key=lambda item: item[:2])
    unread = Counter[str]()
    for _, name, jobs, run in queue:
        try:
            _read(gh, report, name, jobs, run)
        except (BudgetSpent, OSError, ValueError):
            unread[name] += 1
    report.gaps += [f"{name}: jobs of {n} runs not read" for name, n in unread.items()]
    report.rows = {
        key: row for key, row in report.rows.items() if row.measured or row.unknown
    }
    return report


def _plain(text: str) -> str:
    """One harmless line: a pull request may name its jobs as it likes."""
    return re.sub(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]+", " ", text)[:120]


def _cell(text: str) -> str:
    return html.escape(_plain(text)).replace("|", "&#124;")


def _ordered(report: Report) -> list[Row]:
    order = ["cancelled at its limit", f"{WARN_PERCENT}% or more", "unknown"]
    return sorted(
        report.rows.values(),
        key=lambda r: (
            order.index(r.status) if r.status in order else len(order),
            -(r.share or 0),
            r.workflow,
            r.name,
        ),
    )


def _longest(row: Row) -> str:
    limit = "unknown limit" if row.limit is None else f"{row.limit * 60:g} s"
    if row.longest < 0:
        return f"unknown of {limit}"
    share = "" if row.share is None else f" ({row.share}%)"
    return f"{row.longest} s of {limit}{share}"


def summary(report: Report) -> str:
    """The report as Markdown."""
    rows = _ordered(report)
    warned = sum(1 for row in rows if row.near)
    unknown = sum(1 for row in rows if row.status == "unknown")
    lines = [
        f"## Job time limits, {report.day} (UTC)",
        "",
        (
            f"{warned} jobs reached {WARN_PERCENT}% of their own `timeout-minutes`. "
            f"Unknown: {unknown} jobs and {len(report.gaps)} gaps in the data."
        ),
        "",
        (
            f"Read the jobs of {report.read} runs. Another {report.short} runs ended before "
            f"{WARN_PERCENT}% of the shortest limit in their workflow. "
            "A job that is not listed was in none of the runs read."
        ),
        "",
    ]
    lines += [f"- Unknown: {_cell(gap)}" for gap in report.gaps]
    if report.gaps:
        lines.append("")
    if rows:
        lines += [
            (
                "| Workflow | Job | Longest run | Status | Measured | "
                f"{WARN_PERCENT}% or more | Cancelled at limit | Unknown |"
            ),
            "| --- | --- | --- | --- | --- | --- | --- | --- |",
        ]
    for row in rows:
        longest = _longest(row)
        if row.url.startswith("https://github.com/"):
            longest = f'<a href="{_cell(row.url)}">{longest}</a>'
        lines.append(
            f"| {_cell(row.workflow)} | {_cell(row.name)} | {longest} | {row.status} | "
            f"{row.measured} | {row.near} | {row.stopped} | {row.unknown} |"
        )
    return "\n".join(lines) + "\n"


def commands(report: Report) -> list[str]:
    """Workflow commands: the jobs near their limit, worst first, and whether data is missing."""

    def command(level: str, text: str) -> str:
        return f"::{level} title=Job time limits::{_plain(text).replace('%', '%25')}"

    near = [row for row in _ordered(report) if row.near]
    shown = near if len(near) <= MAX_WARNINGS else near[: MAX_WARNINGS - 1]
    lines = [
        # The figures first: `_plain` may cut a long job name.
        command("warning", f"{_longest(row)}, {row.status}: {row.name}, {row.workflow}")
        for row in shown
    ]
    if len(near) > len(shown):
        lines.append(
            command("warning", f"{len(near) - len(shown)} more jobs, see the summary")
        )
    unknown = sum(1 for row in report.rows.values() if row.status == "unknown")
    if unknown or report.gaps:
        lines.append(
            command(
                "notice",
                f"unknown: {unknown} jobs and {len(report.gaps)} gaps, see the summary",
            )
        )
    return lines


class Reader(GitHub):
    """GitHub with a bound on calls and time, which stops for good once GitHub refuses."""

    def __init__(self, repo: str, token: str) -> None:
        super().__init__(repo, token)
        self.left = MAX_CALLS
        self.deadline = time.monotonic() + BUDGET_S

    def call(self, method: str, path: str, body: Any = None) -> Any:
        if self.left <= 0:
            raise BudgetSpent("the report's share of GitHub calls is used up")
        self.left -= 1
        try:
            return super().call(method, path, body)
        except urllib.error.HTTPError as exc:
            if exc.code in (
                403,
                429,
            ):  # rate limited: more calls would only make it worse
                self.left = 0
            raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="job_limits", description=(__doc__ or "").splitlines()[0]
    )
    parser.add_argument("--date", help="UTC day (default: yesterday)")
    args = parser.parse_args(argv)
    try:
        day = (
            dt.date.fromisoformat(args.date)
            if args.date
            else dt.datetime.now(dt.UTC).date() - dt.timedelta(days=1)
        )
        gh = Reader(os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_TOKEN"])
        report = collect(gh, day)
        text = summary(report)
        if os.environ.get("GITHUB_STEP_SUMMARY"):
            with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as fh:
                fh.write(text)
        print(text)
        for line in commands(report):
            print(line)
    except Exception as exc:  # noqa: BLE001 - a report never fails the run it is part of
        print(
            f"::warning title=Job time limits::unknown: no report ({type(exc).__name__})"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
