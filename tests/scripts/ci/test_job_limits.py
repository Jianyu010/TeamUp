"""Unit tests for scripts/ci/job_limits.py."""

from __future__ import annotations

import datetime as dt
import http.client
import re
import urllib.error
from email.message import Message
from pathlib import Path
from typing import Any

import pytest

from scripts.ci import job_limits
from scripts.ci.gate import BudgetSpent
from scripts.ci.job_limits import read_limits

ROOT = Path(__file__).resolve().parents[3]
DAY = dt.date(2026, 12, 24)
START = dt.datetime(2026, 12, 24, 10, 0, tzinfo=dt.UTC)
CROSS = "3 · Linux ST · 跨组件"
WORKFLOW = f"""\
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


def _job(seconds: int, name: str = CROSS, **fields: Any) -> dict[str, Any]:
    return {
        "name": name,
        "status": "completed",
        "conclusion": "success",
        "started_at": _time(0),
        "completed_at": _time(seconds),
        "steps": [{}],
        "html_url": "https://github.com/acme/teamup/actions/runs/1/job/2",
        **fields,
    }


def _run(id_: int = 1, wall: int = 900, attempt: int = 1) -> dict[str, Any]:
    times = {"run_started_at": _time(0), "updated_at": _time(wall)}
    return {"id": id_, "run_attempt": attempt, **times}


class FakeGitHub:
    """Runs per workflow file and jobs per run; an exception in either place is raised."""

    def __init__(self, runs: dict[str, Any], jobs: dict[int, Any]) -> None:
        self.runs, self.jobs = runs, jobs
        self.read: list[int] = []
        self.deadline = 1.0

    def pages(self, path: str, key: str) -> Any:
        if self.deadline == 0:
            raise BudgetSpent(path)
        if found := re.fullmatch(
            r"/actions/workflows/(.+)/runs\?created=2026-12-24", path
        ):
            assert key == "workflow_runs"
            answer = self.runs.get(found[1], [])
        else:
            found = re.fullmatch(r"/actions/runs/(\d+)/jobs\?filter=all", path)
            assert found and key == "jobs"
            self.read.append(int(found[1]))
            answer = self.jobs[int(found[1])]
        if isinstance(answer, Exception):
            raise answer
        return answer


def _http(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("u", code, "no", Message(), None)


@pytest.fixture
def rows(tmp_path):
    """Rows for the runs of ``pr.yml`` (or of several files), one list of jobs per run."""

    def collect(*jobs: Any, text: str = WORKFLOW, gh: Any = None) -> Any:
        for file in job_limits.WORKFLOWS:
            (tmp_path / file).write_text(text, encoding="utf-8")
        runs = {"pr.yml": [_run(n) for n in range(len(jobs))]}
        gh = gh or FakeGitHub(runs, dict(enumerate(jobs)))
        return job_limits.collect(gh, DAY, tmp_path)

    return collect


# --- the limits, from the workflow files -------------------------------------------------------


def test_every_test_job_of_this_repository_has_a_limit_that_can_be_read() -> None:
    folder = ROOT / ".github/workflows"
    for file in job_limits.WORKFLOWS:
        text = (folder / file).read_text(encoding="utf-8")
        own = re.findall(r"^    timeout-minutes: (\d+)", text, re.MULTILINE)
        names = re.findall(r"^    name: (.+)", text, re.MULTILINE)
        assert read_limits(text) == dict(zip(names, map(int, own), strict=True)), file


def test_the_workflows_that_run_tests_are_the_ones_covered() -> None:
    folder = ROOT / ".github/workflows"
    tests = re.compile(r"pytest|tests\.scenarios|node --test")
    found = {f.name for f in folder.iterdir() if tests.search(f.read_text("utf-8"))}
    assert found == set(job_limits.WORKFLOWS)


def test_the_job_limit_is_read_and_not_the_limit_of_a_step() -> None:
    assert read_limits(WORKFLOW) == {CROSS: 15}
    without = WORKFLOW.replace("    timeout-minutes: 15", "    env:", 1)
    assert read_limits(without) == {CROSS: 360}  # GitHub's default, not the step's 5


@pytest.mark.parametrize(
    "line",
    [
        "    timeout-minutes: ${{ inputs.limit }}",
        "    timeout-minutes:",
        "    'timeout-minutes': 20",
        "    <<: *defaults",
    ],
)
def test_a_limit_that_is_not_understood_is_unknown_and_not_the_default(
    line, rows
) -> None:
    text = re.sub(r"(?m)^    timeout-minutes: 15.*$", line, WORKFLOW)
    assert read_limits(text) == {CROSS: None}
    (row,) = rows([_job(100)], text=text)
    assert (row.status, row.seen) == ("unknown limit", "100 s")


def test_a_here_document_is_not_a_merge_key() -> None:
    text = (
        "jobs:\n  a:\n    runs-on: x\n    steps:\n      - run: |\n          cat <<EOF\n"
    )
    assert read_limits(text) == {"a": 360}


@pytest.mark.parametrize("quote", ['"', "'"])
def test_quoted_jobs_keep_their_own_limits(quote) -> None:
    text = (
        "jobs:\n  a:\n    runs-on: x\n"
        f"  {quote}b{quote}: # note\n    runs-on: x\n    timeout-minutes: 5\n"
        f"  c:\n    name: {quote}3 · C # 1{quote} # note\n    runs-on: x\n"
        "    timeout-minutes: 7\n"
    )
    assert read_limits(text) == {"a": 360, "b": 5, "3 · C # 1": 7}


@pytest.mark.parametrize(
    "line", ["  b : # x", "  ? b", "  b: {runs-on: x}", "  b: &anchor", '  "b\\x20c":']
)
def test_a_job_line_that_is_not_understood_refuses_the_file(rows, line) -> None:
    text = f"jobs:\n  a:\n    runs-on: x\n{line}\n    timeout-minutes: 5\n"
    with pytest.raises(ValueError, match="job line"):
        read_limits(text)
    found = rows([_job(100, "a")], text=text)
    assert {(r.status, r.sampled) for r in found} == {
        ("unknown", "workflow file not understood")
    }


def test_keys_after_the_jobs_are_not_jobs() -> None:
    assert read_limits(WORKFLOW + "env:\n  A: b\n") == {CROSS: 15}
    with pytest.raises(ValueError, match="jobs"):
        read_limits("jobs: {a: {runs-on: x}}\n")


def test_one_name_with_two_limits_is_unknown() -> None:
    two = WORKFLOW + WORKFLOW.replace("jobs:\n  cross", "  b").replace(": 15", ": 60")
    assert read_limits(two) == {CROSS: None}


# --- one job against its limit -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("seconds", "percent", "status"),
    [
        # `3 · Linux ST · 跨组件` on 2026-12-25 (#840).
        (560, 62.2, "under 70%"),
        (624, 69.3, "under 70%"),
        (629, 69.8, "under 70%"),
        (630, 70.0, "70% or more"),
        # `3 · Linux UT` before it was split (#782).
        (839, 93.2, "70% or more"),
        (880, 97.7, "70% or more"),
    ],
)
def test_the_warning_starts_at_70_percent_of_the_jobs_own_limit(
    rows, seconds, percent, status
) -> None:
    found = rows([_job(seconds)])
    assert [(r.percent, r.status) for r in found] == [(percent, status)]
    warning = (
        f"::warning title=Job time limits::{CROSS} in pr.yml: {seconds} s of 900 s "
        f"({percent}%25), 70%25 or more, read 1 of 1 runs"
    )
    assert job_limits.commands(found) == ([warning] if seconds >= 630 else [])


def test_a_share_just_below_70_is_not_shown_as_70(rows) -> None:
    (row,) = rows([_job(3779)], text=WORKFLOW.replace(": 15", ": 90"))
    assert (row.percent, row.status) == (69.9, "under 70%")


@pytest.mark.parametrize("conclusion", ["cancelled", "timed_out"])
def test_a_job_that_ran_for_its_whole_limit_comes_first(rows, conclusion) -> None:
    text = WORKFLOW + "  b:\n    runs-on: x\n    timeout-minutes: 10\n"
    found = rows([_job(599, "b"), _job(900, conclusion=conclusion)], text=text)
    assert [r.name for r in found] == [CROSS, "b"]
    assert found[0].status == "cancelled at its limit"
    assert "cancelled at its limit" in job_limits.commands(found)[0]
    # The same time without a cancellation is only near the limit.
    assert rows([_job(900)])[0].status == "70% or more"


@pytest.mark.parametrize(
    ("job", "status"),
    [
        (_job(100, status="in_progress"), "unknown"),
        (_job(100, completed_at=None), "unknown"),
        (_job(100, started_at="soon"), "unknown"),
        (_job(-5), "unknown"),
        (_job(100, name="renamed by a pull request"), "unknown limit"),
        (_job(200, conclusion="cancelled"), "highest seen"),
    ],
)
def test_missing_data_is_never_shown_as_fine(rows, job, status) -> None:
    found = rows([job])
    assert [r.status for r in found] == [status]
    assert (job_limits.commands(found) == []) == (status == "highest seen")


def test_a_job_without_a_known_time_has_no_percentage(rows) -> None:
    (row,) = rows([_job(100, status="in_progress")])
    assert (row.seen, row.status) == ("no time of 900 s", "unknown")
    assert "%" not in job_limits.summary([row], DAY)


def test_a_job_that_never_started_is_left_out(rows) -> None:
    never = _job(0, conclusion="cancelled", steps=[])
    assert rows([never, _job(0, conclusion="skipped")]) == []


def test_an_attempt_that_ran_out_of_time_is_not_hidden_by_its_re_run(rows) -> None:
    (row,) = rows([_job(905, conclusion="cancelled"), _job(100)])
    assert (row.status, row.longest) == ("cancelled at its limit", 905)


# --- the sample --------------------------------------------------------------------------------


def test_the_sample_takes_re_runs_and_runs_that_lasted_about_the_longest_limit() -> (
    None
):
    walls = {1: 20, 2: 900, 3: 40_000, 4: 1000, 5: 700}
    runs = [_run(n, wall) for n, wall in walls.items()] + [_run(6, 5, attempt=2)]
    assert [r["id"] for r in job_limits.sample(runs, 15)] == [6, 2, 4, 5, 1, 3]


def test_a_sample_is_said_and_never_called_under_70_percent(rows, monkeypatch) -> None:
    monkeypatch.setattr(job_limits, "SAMPLE", 2)
    found = rows(*[[_job(100)]] * 3)
    assert [(r.status, r.read, r.runs) for r in found] == [("highest seen", 2, 3)]
    assert "| highest seen | read 2 of 3 runs |" in job_limits.summary(found, DAY)
    assert [r.status for r in rows(*[[_job(100)]] * 2)] == ["under 70%"]


@pytest.mark.parametrize(
    "error",
    [
        _http(404),
        _http(502),
        http.client.IncompleteRead(b""),
        TimeoutError(),
        OSError(),
    ],
)
def test_a_run_that_cannot_be_read_counts_and_the_others_are_kept(rows, error) -> None:
    (row,) = rows([_job(100)], error, [_job(200)])
    assert (row.longest, row.read, row.runs) == (200, 2, 3)
    assert row.status == "highest seen"


@pytest.mark.parametrize("code", [403, 429])
def test_no_call_follows_once_github_refuses(rows, code) -> None:
    jobs = {0: [_job(100)], 1: _http(code), 2: [_job(200)]}
    gh = FakeGitHub({"nightly.yml": [_run(n) for n in jobs]}, jobs)
    found = rows(gh=gh)
    assert gh.read == [0, 1]
    assert [(r.workflow, r.status, r.read, r.runs) for r in found] == [
        ("nightly.yml", "highest seen", 1, 3),
        ("weekly.yml", "unknown", 0, 0),
        ("pr.yml", "unknown", 0, 0),
    ]


@pytest.mark.parametrize("code", [403, 429])
def test_no_call_follows_a_refused_run_list(rows, code) -> None:
    gh = FakeGitHub(
        {"nightly.yml": _http(code), "weekly.yml": [_run(1)]}, {1: [_job(100)]}
    )
    found = rows(gh=gh)
    assert gh.deadline == 0 and gh.read == []
    assert [r.note for r in found] == ["run list not read"] * 3


@pytest.mark.parametrize("error", [_http(502), TimeoutError(), _http(429)])
def test_a_run_list_that_was_not_read_says_so(rows, error) -> None:
    found = rows(gh=FakeGitHub({"pr.yml": error}, {}))
    text = job_limits.summary(found, DAY)
    assert "| pr.yml | `all jobs` | no time | unknown | run list not read |" in text
    assert "0 of 0 runs" not in text and "unknown limit" not in text
    assert "; pr.yml: run list not read" in job_limits.commands(found)[-1]


def test_a_workflow_of_which_nothing_was_read_is_unknown(rows) -> None:
    (row,) = rows(_http(500), _http(500))
    assert (row.name, row.status, row.read, row.runs) == (
        "all jobs",
        "unknown",
        0,
        2,
    )
    assert row.sampled == "read 0 of 2 runs"
    gh = FakeGitHub({"weekly.yml": http.client.IncompleteRead(b"")}, {})
    assert [r.workflow for r in rows(gh=gh)] == ["weekly.yml"]


def test_the_same_job_name_in_two_workflows_stays_two_rows(rows) -> None:
    gh = FakeGitHub(
        {"pr.yml": [_run(1)], "weekly.yml": [_run(2), _run(3)]},
        {1: [_job(800)], 2: [_job(100)], 3: [_job(100)]},
    )
    assert [(r.workflow, r.longest, r.runs) for r in rows(gh=gh)] == [
        ("pr.yml", 800, 1),
        ("weekly.yml", 100, 2),
    ]


# --- the output --------------------------------------------------------------------------------


def test_a_job_name_from_a_pull_request_cannot_write_commands_or_markup() -> None:
    name = "x\n::error::y ##[error]z | ![i](https://e.vil/a) `<b>` @me %0A"
    row = job_limits.Row("pr.yml", name, 1, longest=50, read=1, runs=1)
    (command,) = job_limits.commands([row])
    table = job_limits.summary([row], DAY).splitlines()[-1]
    for text in (command.split("limits::")[1], table.split("|")[2].strip(" `")):
        assert not re.search(r"[\n#\[\]!<>`@|/]|::|%0A", text), text
    assert table.count("|") == 6


@pytest.fixture
def github(monkeypatch, tmp_path):
    """``main`` with a quota and a result; returns the days it collected."""
    monkeypatch.setenv("GITHUB_REPOSITORY", "acme/teamup")
    monkeypatch.setenv("GITHUB_TOKEN", "x")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary.md"))
    days: list[dt.date] = []

    def start(result: Any, left: int = 1000) -> list[dt.date]:
        def collect(gh: Any, day: dt.date) -> Any:
            assert gh.deadline is not None
            days.append(day)
            if isinstance(result, Exception):
                raise result
            return result

        quota = {"resources": {"core": {"remaining": left}}}
        monkeypatch.setattr(job_limits.GitHub, "call", lambda *_: quota)
        monkeypatch.setattr(job_limits, "collect", collect)
        return days

    return start


def test_only_commands_go_to_the_log_and_the_table_to_the_summary(
    github, tmp_path, capsys
) -> None:
    near = job_limits.Row("pr.yml", CROSS, 15, longest=880, read=1, runs=1)
    days = github([near])
    assert job_limits.main(["--date", "2026-12-24"]) == 0
    assert days == [DAY]
    assert CROSS in (tmp_path / "summary.md").read_text(encoding="utf-8")
    assert capsys.readouterr().out.splitlines() == job_limits.commands([near])


def test_the_default_day_is_yesterday_in_utc(github, monkeypatch) -> None:
    class Clock(dt.datetime):
        @classmethod
        def now(cls, tz: Any = None) -> Any:
            assert tz is dt.UTC
            return cls(2026, 12, 25, 0, 30, tzinfo=tz)

    days = github([])
    monkeypatch.setattr(job_limits.dt, "datetime", Clock)
    assert job_limits.main([]) == 0
    assert days == [DAY]


@pytest.mark.parametrize(("left", "ran"), [(499, False), (500, True)])
def test_a_low_quota_is_left_to_the_merge_gate(github, capsys, left, ran) -> None:
    days = github([], left)
    assert job_limits.main([]) == 0
    assert bool(days) == ran
    assert ("skipped, 499 API calls left" in capsys.readouterr().out) != ran


def test_the_command_never_fails(github, capsys) -> None:
    github(RuntimeError("no"))
    assert job_limits.main([]) == 0
    assert "::no report: RuntimeError" in capsys.readouterr().out


def test_the_dashboard_job_can_only_read_and_cannot_fail_the_run() -> None:
    text = (ROOT / ".github/workflows/dashboard.yml").read_text(encoding="utf-8")
    publish, job = text.split("\n  job-limits:\n")
    assert "scripts.ci.job_limits" not in publish
    assert "run: python3 -E -s -m scripts.ci.job_limits" in job
    assert "\n    continue-on-error: true\n" in job and "needs:" not in job
    permissions = re.search(r"\n    permissions:\n((?:      .+\n)+)", job)
    assert permissions
    granted = [line.split("#")[0].strip() for line in permissions[1].splitlines()]
    assert granted == ["actions: read", "contents: read"]
