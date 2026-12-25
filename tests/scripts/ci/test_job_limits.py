"""Unit tests for scripts/ci/job_limits.py."""

from __future__ import annotations

import datetime as dt
import re
import urllib.error
from email.message import Message
from pathlib import Path
from typing import Any

import pytest

from scripts.ci import gate, job_limits
from scripts.ci.gate import BudgetSpent
from scripts.ci.job_limits import read_jobs

ROOT = Path(__file__).resolve().parents[3]
DAY = dt.date(2026, 12, 24)
START = dt.datetime(2026, 12, 24, 10, 0, tzinfo=dt.UTC)
CROSS = "3 · Linux ST · 跨组件"
WORKFLOW = f"""\
name: CI
on:
  push:
jobs:
  cross:
    name: {CROSS}
    runs-on: ubuntu-24.04
    timeout-minutes: 15 # split it, do not raise it
    steps:
      - run: x
        timeout-minutes: 5
"""


def _time(seconds: int) -> str:
    return (START + dt.timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _job(seconds: int | None, name: str = CROSS, **fields: Any) -> dict[str, Any]:
    return {
        "name": name,
        "status": "completed",
        "conclusion": "success",
        "started_at": _time(0),
        "completed_at": None if seconds is None else _time(seconds),
        "runner_id": 1,
        "steps": [{}],
        "html_url": "https://github.com/acme/teamup/actions/runs/1/job/2",
        **fields,
    }


def _run(id_: int = 1, wall: int = 5000, **fields: Any) -> dict[str, Any]:
    return {
        "id": id_,
        "status": "completed",
        "run_attempt": 1,
        "run_started_at": _time(0),
        "updated_at": _time(wall),
        **fields,
    }


class FakeGitHub:
    """Runs per workflow file and jobs per run; an exception in either place is raised."""

    def __init__(self, runs: dict[str, Any], jobs: dict[int, Any]) -> None:
        self.runs, self.jobs = runs, jobs
        self.read: list[int] = []

    def pages(self, path: str, key: str | None = None, limit: int = 30) -> Any:
        if found := re.fullmatch(r"/actions/workflows/(.+)/runs\?created=(.+)", path):
            assert (key, found[2]) == ("workflow_runs", "2026-12-24")
            answer = self.runs.get(found[1], [])
        else:
            found = re.fullmatch(r"/actions/runs/(\d+)/jobs\?filter=all", path)
            assert found and key == "jobs"
            self.read.append(int(found[1]))
            answer = self.jobs[int(found[1])]
        if isinstance(answer, Exception):
            raise answer
        return answer


def _report(tmp_path: Path, *jobs: dict[str, Any], text: str = WORKFLOW) -> Any:
    (tmp_path / "ci.yml").write_text(text, encoding="utf-8")
    gh = FakeGitHub({"ci.yml": [_run()]}, {1: list(jobs)})
    return job_limits.collect(gh, DAY, tmp_path)  # type: ignore[arg-type]


def _only(report: Any) -> Any:
    (row,) = report.rows.values()
    return row


# --- the limits, from the workflow files -------------------------------------------------------


def test_every_job_of_this_repository_has_a_limit_that_can_be_read() -> None:
    seen = 0
    for file in sorted((ROOT / ".github/workflows").glob("*.yml")):
        text = file.read_text(encoding="utf-8")
        jobs = read_jobs(text)
        # Counted another way: one `runs-on` per job, and the job-level limits in file order.
        assert len(jobs) == len(re.findall(r"^    runs-on:", text, re.MULTILINE)), (
            file.name
        )
        limits = re.findall(r"^    timeout-minutes: (\d+)", text, re.MULTILINE)
        assert [job.limit for job in jobs] == [float(n) for n in limits], file.name
        seen += len(jobs)
    assert seen > 40


def test_the_job_limit_is_read_and_not_the_limit_of_a_step() -> None:
    (job,) = read_jobs(WORKFLOW)
    assert (job.literal, job.limit) == (CROSS, 15)
    (job,) = read_jobs(WORKFLOW.replace("    timeout-minutes: 15", "    env:", 1))
    assert job.limit == 360  # GitHub's default, not the step's 5


@pytest.mark.parametrize(
    "line",
    [
        "    timeout-minutes: ${{ inputs.limit }}",
        "    timeout-minutes: *limit",
        "    timeout-minutes:",
        "    <<: *defaults",
    ],
)
def test_a_limit_that_is_not_a_plain_number_is_unknown_and_not_the_default(
    line: str,
) -> None:
    text = re.sub(r"(?m)^    timeout-minutes: 15.*$", line, WORKFLOW)
    (job,) = read_jobs(text)
    assert job.limit is None


@pytest.mark.parametrize(
    "text",
    [
        "name: CI\n",
        "jobs:\n    a:\n        runs-on: x\n",
        "jobs:\n  a: {runs-on: x, timeout-minutes: 5}\n",
        "jobs: {a: {runs-on: x}}\n",
    ],
)
def test_an_unusual_layout_is_refused_instead_of_misread(text: str) -> None:
    with pytest.raises(job_limits.Unreadable):
        read_jobs(text)


@pytest.mark.parametrize(
    ("spelled", "shown"),
    [
        ("'3 · A # B'", "3 · A # B"),
        ('"3 · A" # note', "3 · A"),
        ("3 · A # note", "3 · A"),
    ],
)
def test_quotes_and_comments_do_not_change_a_job_name(spelled: str, shown: str) -> None:
    (job,) = read_jobs(WORKFLOW.replace(CROSS, spelled))
    assert job.literal == shown


def test_matrix_jobs_and_called_workflows_find_their_own_definition() -> None:
    jobs = read_jobs(
        "jobs:\n"
        "  unit:\n    name: UT\n    strategy:\n      matrix: {os: [a, b]}\n"
        "    runs-on: x\n    timeout-minutes: 10\n"
        "  shown:\n    name: ST ${{ matrix.os }} end\n    strategy:\n      matrix: {os: [a]}\n"
        "    runs-on: x\n    timeout-minutes: 20\n"
        "  plain:\n    runs-on: x\n    timeout-minutes: 30\n"
        "  called:\n    uses: ./.github/workflows/other.yml\n"
    )
    for name, limit in {
        "UT (a, 3.12)": 10,
        "ST a end": 20,
        "plain": 30,
        "plain (a)": None,  # it has no matrix, so this is some other job
        "called / build": None,  # its limit is in the called workflow
        "something else": None,
    }.items():
        assert job_limits.limit_of(jobs, name) == limit, name


def test_a_name_that_two_jobs_with_other_limits_may_have_is_unknown() -> None:
    text = "jobs:\n" + "".join(
        f"  {id_}:\n    name: ${{{{ matrix.n }}}}\n    runs-on: x\n    timeout-minutes: {n}\n"
        for id_, n in (("a", 5), ("b", 50))
    )
    assert job_limits.limit_of(read_jobs(text), "x") is None


# --- one job against its limit -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("seconds", "status", "share"),
    [
        # `3 · Linux ST · 跨组件` on 2026-12-25 (#840).
        (560, "under 70%", 62.2),
        (624, "under 70%", 69.3),
        (629, "under 70%", 69.8),
        (630, "70% or more", 70.0),
        # `3 · Linux UT` before it was split (#782).
        (839, "70% or more", 93.2),
        (880, "70% or more", 97.7),
    ],
)
def test_the_warning_starts_at_70_percent_of_the_jobs_own_limit(
    tmp_path, seconds, status, share
) -> None:
    report = _report(tmp_path, _job(seconds))
    row = _only(report)
    assert (row.status, row.share, row.measured) == (status, share, 1)
    warned = [
        c for c in job_limits.commands(report) if c.startswith("::warning title=")
    ]
    assert len(warned) == (seconds >= 630)
    if warned:
        assert f"{seconds} s of 900 s ({share}%25)" in warned[0] and CROSS in warned[0]


def test_a_share_just_below_70_is_not_shown_as_70(tmp_path) -> None:
    text = WORKFLOW.replace("minutes: 15", "minutes: 90")
    row = _only(_report(tmp_path, _job(3779), text=text))
    assert (row.status, row.share) == ("under 70%", 69.9)


def test_a_job_cancelled_by_its_limit_comes_first_and_is_named(tmp_path) -> None:
    text = WORKFLOW + "  b:\n    runs-on: x\n    timeout-minutes: 10\n"
    report = _report(
        tmp_path, _job(599, "b"), _job(904, conclusion="cancelled"), text=text
    )
    first = job_limits.commands(report)[0]
    assert "904 s of 900 s (100.4%25), cancelled at its limit" in first
    assert "| cancelled at its limit | 1 | 1 | 1 | 0 |" in job_limits.summary(report)


def test_a_job_cancelled_early_is_unknown_and_not_fine(tmp_path) -> None:
    row = _only(_report(tmp_path, _job(200, conclusion="cancelled")))
    assert (row.status, row.measured, row.unknown) == ("unknown", 0, 1)
    # Cancelled above the threshold, it did run that long.
    row = _only(_report(tmp_path, _job(700, conclusion="cancelled")))
    assert (row.status, row.stopped) == ("70% or more", 0)


def test_unknown_runs_beside_measured_ones_stay_visible(tmp_path) -> None:
    cut = _job(201, conclusion="cancelled")
    row = _only(_report(tmp_path, _job(300), _job(400), cut))
    assert row.status == "under 70% in 2 of 3, others unknown"


def test_a_job_no_runner_took_is_left_out(tmp_path) -> None:
    never = {"conclusion": "cancelled", "runner_id": 0, "steps": []}
    report = _report(
        tmp_path, _job(0, **never), _job(0, conclusion="skipped", runner_id=None)
    )
    assert report.rows == {}


@pytest.mark.parametrize(
    "job",
    [
        _job(None, status="in_progress", conclusion=None),
        _job(None),
        _job(100, started_at=None),
        _job(-5),
        _job(100, started_at="soon"),
        _job(100, name="renamed by a pull request"),
    ],
)
def test_missing_data_is_unknown_and_not_fine(tmp_path, job) -> None:
    report = _report(tmp_path, job)
    assert _only(report).status == "unknown"
    assert "Unknown: 1 jobs and 0 gaps" in job_limits.summary(report)
    assert job_limits.commands(report) == [
        "::notice title=Job time limits::unknown: 1 jobs and 0 gaps, see the summary"
    ]


# --- a day of runs -----------------------------------------------------------------------------


def test_an_attempt_that_ran_out_of_time_is_not_hidden_by_its_re_run(tmp_path) -> None:
    (tmp_path / "ci.yml").write_text(WORKFLOW, encoding="utf-8")
    # The times of a re-run cover the last attempt alone: 100 s here.
    gh = FakeGitHub(
        {"ci.yml": [_run(wall=100, run_attempt=2)]},
        {1: [_job(905, conclusion="cancelled"), _job(100, started_at=_time(1))]},
    )
    row = _only(job_limits.collect(gh, DAY, tmp_path))  # type: ignore[arg-type]
    assert (row.stopped, row.measured) == (1, 2)


def test_a_job_carried_over_into_a_re_run_counts_once(tmp_path) -> None:
    row = _only(_report(tmp_path, _job(800), _job(800, id=2)))
    assert row.measured == 1


def test_the_same_job_name_in_two_workflows_keeps_two_limits(tmp_path) -> None:
    (tmp_path / "a.yml").write_text(WORKFLOW, encoding="utf-8")
    (tmp_path / "b.yml").write_text(
        WORKFLOW.replace("minutes: 15", "minutes: 60"), encoding="utf-8"
    )
    gh = FakeGitHub(
        {"a.yml": [_run(1)], "b.yml": [_run(2)]}, {1: [_job(800)], 2: [_job(800)]}
    )
    report = job_limits.collect(gh, DAY, tmp_path)  # type: ignore[arg-type]
    assert {k[0]: r.status for k, r in report.rows.items()} == {
        "a.yml": "70% or more",
        "b.yml": "under 70%",
    }


def test_only_a_run_too_short_for_any_warning_is_not_read(tmp_path) -> None:
    text = WORKFLOW + "  b:\n    runs-on: x\n    timeout-minutes: 10\n"
    (tmp_path / "ci.yml").write_text(text, encoding="utf-8")
    runs = [
        _run(1, 419),  # below 70% of the shortest limit, 10 minutes
        _run(2, 420),
        _run(3, 10, status="in_progress"),
        _run(4, 10, updated_at=None),
        _run(5, 10, run_attempt=2),
    ]
    gh = FakeGitHub({"ci.yml": runs}, {n: [_job(9)] for n in range(1, 6)})
    report = job_limits.collect(gh, DAY, tmp_path)  # type: ignore[arg-type]
    assert sorted(gh.read) == [2, 3, 4, 5]
    assert (report.read, report.short) == (4, 1)


def test_a_workflow_with_many_runs_does_not_use_up_the_calls_of_another(
    tmp_path,
) -> None:
    for name in ("a.yml", "b.yml"):
        (tmp_path / name).write_text(WORKFLOW, encoding="utf-8")
    runs = {"a.yml": [_run(n, 5000 + n) for n in range(1, 9)], "b.yml": [_run(20)]}
    gh = FakeGitHub(runs, {n: [_job(9)] for n in range(1, 21)})
    job_limits.collect(gh, DAY, tmp_path)  # type: ignore[arg-type]
    assert gh.read[:3] == [8, 20, 7]  # in turns, longest run first


def test_what_could_not_be_read_is_reported_as_unknown(tmp_path) -> None:
    for name in ("a.yml", "b.yml", "c.yml"):
        (tmp_path / name).write_text(WORKFLOW, encoding="utf-8")
    (tmp_path / "d.yml").write_text("jobs: {}\n", encoding="utf-8")
    refused = urllib.error.HTTPError("u", 404, "no", Message(), None)
    many = [_run(n, 1) for n in range(3, 1003)]
    gh = FakeGitHub(
        {"a.yml": refused, "b.yml": [_run(1), _run(2)], "c.yml": many},
        {1: BudgetSpent("x"), 2: [_job(100)]},
    )
    report = job_limits.collect(gh, DAY, tmp_path)  # type: ignore[arg-type]
    assert report.gaps == [
        "a.yml: runs not listed (HTTPError)",
        "c.yml: only the newest 1000 runs listed",
        "d.yml: limits not readable (no jobs)",
        "b.yml: jobs of 1 runs not read",
    ]
    text = job_limits.summary(report)
    assert "Unknown: 0 jobs and 4 gaps" in text
    assert "- Unknown: b.yml: jobs of 1 runs not read" in text
    assert "::notice" in job_limits.commands(report)[-1]


def test_no_workflow_files_is_a_gap_and_not_a_clean_day(tmp_path) -> None:
    report = job_limits.collect(FakeGitHub({}, {}), DAY, tmp_path)  # type: ignore[arg-type]
    assert report.gaps


# --- the output --------------------------------------------------------------------------------


def test_a_job_name_from_a_pull_request_cannot_write_commands_or_markup(
    tmp_path,
) -> None:
    name = "x\n::error::y | <img src=z> %0A"
    text = "jobs:\n  a:\n    name: ${{ matrix.n }}\n    runs-on: x\n    timeout-minutes: 1\n"
    report = _report(tmp_path, _job(50, name), text=text)
    (command,) = job_limits.commands(report)
    assert command.startswith("::warning title=") and "\n" not in command
    assert "%250A" in command
    row = job_limits.summary(report).splitlines()[-1]
    assert "<img" not in row and row.count("|") == 9


def test_many_warnings_end_with_a_count_of_the_rest(tmp_path) -> None:
    text = "jobs:\n" + "".join(
        f"  j{n}:\n    runs-on: x\n    timeout-minutes: 15\n" for n in range(12)
    )
    report = _report(tmp_path, *[_job(800 + n, f"j{n}") for n in range(12)], text=text)
    commands = job_limits.commands(report)
    assert len(commands) == 10  # GitHub shows no more for one step
    assert "811 s" in commands[0] and "3 more jobs" in commands[-1]


def test_the_command_writes_the_summary_and_never_fails(
    tmp_path, monkeypatch, capsys
) -> None:
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setenv("GITHUB_REPOSITORY", "acme/teamup")
    monkeypatch.setenv("GITHUB_TOKEN", "x")
    near = job_limits.Row("ci.yml", CROSS, 15, 1, 1, 0, 0, 880)
    report = job_limits.Report(DAY, {("ci.yml", CROSS): near})
    monkeypatch.setattr(job_limits, "collect", lambda *_: report)
    assert job_limits.main(["--date", "2026-12-24"]) == 0
    assert CROSS in summary.read_text(encoding="utf-8")
    assert "::warning title=Job time limits::880 s of 900 s" in capsys.readouterr().out

    def broken(*_: Any) -> None:
        raise RuntimeError("no")

    monkeypatch.setattr(job_limits, "collect", broken)
    assert job_limits.main([]) == 0
    assert "unknown: no report (RuntimeError)" in capsys.readouterr().out


def test_the_reader_stops_at_its_share_of_calls_and_when_github_refuses(
    monkeypatch,
) -> None:
    calls: list[str] = []

    def call(self: Any, method: str, path: str, body: Any = None) -> Any:
        calls.append(path)
        if path == "/refused":
            raise urllib.error.HTTPError(path, 403, "rate limit", Message(), None)
        return {}

    monkeypatch.setattr(gate.GitHub, "call", call)
    reader = job_limits.Reader("acme/teamup", "x")
    assert reader.deadline is not None
    reader.left = 1
    reader.call("GET", "/a")
    with pytest.raises(BudgetSpent):
        reader.call("GET", "/b")
    reader = job_limits.Reader("acme/teamup", "x")
    with pytest.raises(urllib.error.HTTPError):
        reader.call("GET", "/refused")
    with pytest.raises(BudgetSpent):
        reader.call("GET", "/c")
    assert calls == ["/a", "/refused"]


def test_the_dashboard_runs_the_report_last_and_never_fails_from_it() -> None:
    text = (ROOT / ".github/workflows/dashboard.yml").read_text(encoding="utf-8")
    last = text.split("      - name: ")[-1]
    assert "run: python3 -E -s -m scripts.ci.job_limits" in last
    assert "continue-on-error: true" in last
    assert "'*/.github/workflows/*'" in text  # the limits come from these files
