"""The merge gate rules (scripts/ci_gate.py; ported from PPMA)."""

from __future__ import annotations

import base64
import io
import json
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from contextlib import suppress
from email.message import Message
from typing import Any, Self

import pytest

from scripts.ci import gate as ci_gate
from scripts.ci.gate import (
    AUTO_PENDING,
    AUTO_SUCCESS,
    BASE_CHANGED,
    BRANCH_OVERRIDE_SUCCESS,
    BRANCH_SUCCESS,
    CALL_RETRIES,
    CHANGED,
    FORK_SUCCESS,
    HOLD,
    LABEL,
    NO_REVIEW,
    OVERRIDE_SUCCESS,
    RETRY_BACKOFF_S,
    REVIEW_AUTHOR,
    REVIEW_CLEAN,
    REVIEW_HEADING,
    REVIEW_WORKFLOW,
    SWEEP_SLOT_S,
    UNATTRIBUTED,
    UNCHECKED,
    UNTRUSTED,
    WAITING,
    BudgetSpent,
    GitHub,
    auto,
    auto_for_sha,
    guard,
    ready_is_stale,
    request_review,
    revoke,
    sweep,
    tier1_problems,
    tier1_workflow_failed,
)

SHA = "a" * 40
OLD = "b" * 40
REQUIRED = ["check", "hygiene"]
GREEN = [
    {
        "name": "check",
        "status": "completed",
        "conclusion": "success",
        "started_at": "1",
    },
    {
        "name": "hygiene",
        "status": "completed",
        "conclusion": "success",
        "started_at": "1",
    },
]
MARK = f"<!-- opencode-review:sha={SHA} -->"
CLEAN = f"{REVIEW_HEADING}\n\n{REVIEW_CLEAN}\n\n{MARK}"
REVIEWED_AT = "2026-10-20T04:05:00Z"
REVIEW = {"user": {"login": REVIEW_AUTHOR}, "body": CLEAN, "submitted_at": REVIEWED_AT}
REVIEW_RUN = {
    "id": 11,
    "display_title": f"OpenCode review of #7 at {SHA}",
    "status": "completed",
    "conclusion": "success",
    "run_attempt": 1,
    "created_at": "2026-10-20T03:59:50Z",
    "run_started_at": "2026-10-20T04:00:00Z",
    "updated_at": "2026-10-20T04:06:00Z",
}
REVIEW_JOB = {
    "name": "review",
    "status": "completed",
    "conclusion": "success",
    "started_at": "2026-10-20T04:01:00Z",
    "completed_at": "2026-10-20T04:05:30Z",
}


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    """The re-judge pause (and the mergeable wait) take no real time in tests."""
    monkeypatch.setattr(time, "sleep", lambda _s: None)


@pytest.fixture
def autos(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Hand-offs to the automatic route, for the guard tests that only check the hand-off."""
    calls: list[int] = []
    monkeypatch.setattr(
        "scripts.ci.gate.auto", lambda gh, number, *a, **k: calls.append(number)
    )
    return calls


class FakeGitHub(GitHub):
    """Canned PR state for the gate and the automatic route; records statuses."""

    def __init__(self, pull: dict[str, Any] | None = None) -> None:
        super().__init__("o/r", "t")
        self.pr: dict[str, Any] = {
            "number": 7,
            "created_at": "2026-10-15T00:00:00Z",
            "state": "open",
            "draft": False,
            "mergeable": True,
            "labels": [],
            "head": {"sha": SHA},
            "base": {"sha": OLD, "ref": "main"},
            "user": {"login": "dev"},
            "author_association": "OWNER",
            "title": "A change",
            "body": "Refs #3",
            **(pull or {}),
        }
        self.issue_list: dict[int, dict[str, Any]] = {3: {"number": 3}}
        self.paths = ["src/x/src/lib.rs"]
        self.review_list: list[dict[str, Any]] = [dict(REVIEW)]
        self.review_run_list: list[dict[str, Any]] = [dict(REVIEW_RUN)]
        self.review_job_of: dict[int, list[dict[str, Any]]] = {11: [dict(REVIEW_JOB)]}
        self.job_reads: list[int] = []
        self.forced: list[bool] = []
        self.thread_list: list[dict[str, Any]] = []
        self.comment_list: list[dict[str, Any]] = []
        self.dispatched: list[tuple[int, str]] = []
        self.reran: list[str] = []
        self.roles: dict[str, str] = {"maintainer": "admin", "dev": "write"}
        self.labeler = "maintainer"
        self.removed = 0
        self.comments: list[str] = []
        self.runs: list[dict[str, Any]] = list(GREEN)
        self.workflow_run_list: list[dict[str, Any]] = []
        self.workflow_run_fail = False
        self.heads = [7]
        self.posted: list[tuple[str, str, str]] = []
        self.layer1: dict[str, tuple[str, str]] = {}
        self.layer1_posts: list[tuple[str, str]] = []
        self.base_changed = ""
        self.gates: dict[str, str] = {}
        self.waits: list[bool] = []
        self.reads = 0
        self.retarget_to = ""
        self.later: dict[str, Any] = {}
        self.later_from = 2
        self.recovers_after = 0

    def call(self, method: str, path: str, body: Any = None) -> Any:
        if path.startswith("/statuses/"):
            if body["context"] != "merge-gate":  # layer-1 reports are kept apart
                self.layer1[body["context"]] = (body["state"], body["description"])
                self.layer1_posts.append((body["context"], body["target_url"]))
                return None
            self.posted.append(
                (path.removeprefix("/statuses/"), body["state"], body["description"])
            )
        if path.endswith("/rerun"):
            self.reran.append(path)
        return None

    def files(self, number: int) -> list[str]:
        return self.paths

    def file_entries(self, number: int) -> list[dict[str, Any]]:
        return getattr(self, "entries", None) or [
            {"filename": p, "status": "modified", "patch": ""} for p in self.paths
        ]

    def reviews(self, number: int) -> list[dict[str, Any]]:
        return self.review_list

    def review_runs(self, *_wanted: Any) -> list[dict[str, Any]]:
        return self.review_run_list

    def review_jobs(self, run_id: int) -> list[dict[str, Any]]:
        self.job_reads.append(run_id)
        return self.review_job_of.get(run_id, [])

    def dispatch_review(self, number: int, sha: str, force: bool = False) -> None:
        self.dispatched.append((number, sha))
        self.forced.append(force)

    def threads(self, number: int) -> list[dict[str, Any]]:
        return self.thread_list

    def issue_comments(self, number: int, since: str) -> list[dict[str, Any]]:
        return self.comment_list

    def role(self, user: str) -> str:
        return self.roles.get(user, "read")

    def labeled_by(self, number: int) -> str:
        return self.labeler

    def remove_label(self, number: int) -> None:
        self.removed += 1
        self.pr["labels"] = [x for x in self.pr["labels"] if x["name"] != LABEL]

    def comment(self, number: int, text: str) -> None:
        self.comments.append(text)

    def pull(self, number: int, wait: bool = True) -> dict[str, Any]:
        self.waits.append(wait)
        self.reads += 1
        if self.retarget_to and self.reads > 1:  # retargeted after the first read
            return {**self.pr, "base": {**self.pr["base"], "ref": self.retarget_to}}
        if self.recovers_after and self.reads >= self.recovers_after + 2:
            return self.pr  # GitHub finished recomputing
        if (
            self.later and self.reads >= self.later_from
        ):  # changed after an earlier read
            return {**self.pr, **self.later}
        return self.pr

    def check_runs(self, sha: str) -> list[dict[str, Any]]:
        return self.runs

    def workflow_runs(self, sha: str) -> list[dict[str, Any]]:
        if self.workflow_run_fail:
            raise urllib.error.HTTPError("x", 500, "boom", Message(), None)
        return self.workflow_run_list

    def open_pulls_with_head(self, sha: str) -> list[int]:
        return self.heads

    def base_changed_at(self, number: int) -> str:
        return self.base_changed

    def open_pulls(self) -> list[dict[str, Any]]:
        return [self.pr]

    def gate_description(self, sha: str) -> str:
        return self.gates.get(sha, "")

    def status_of(self, sha: str, context: str) -> tuple[str, str]:
        return self.layer1.get(context, ("", ""))

    def issue(self, number: int) -> dict[str, Any] | None:
        return self.issue_list.get(number)


def _event(
    action: str,
    label: str | None = None,
    labels: tuple[str, ...] = (),
    changes: dict[str, Any] | None = None,
) -> dict[str, Any]:
    event: dict[str, Any] = {
        "action": action,
        "sender": {"login": "someone"},
        "pull_request": {
            "number": 7,
            "author_association": "OWNER",
            "head": {"sha": SHA},
            "labels": [{"name": n} for n in labels],
        },
    }
    if label is not None:
        event["label"] = {"name": label}
    if changes is not None:
        event["changes"] = changes
    return event


def _state(gh: FakeGitHub) -> str:
    auto(gh, 7, REQUIRED, "run")
    assert len(gh.posted) <= 1
    return gh.posted[0][1] if gh.posted else "none"


def _reason(gh: FakeGitHub) -> str:
    auto(gh, 7, REQUIRED, "run")
    return gh.posted[-1][2]


# --- guard (what a gate event does) ----------------------------------------------------------


def test_a_new_pr_starts_pending() -> None:
    gh = FakeGitHub()
    assert guard(gh, _event("opened"), REQUIRED, "run") is False
    assert gh.posted == [(SHA, "pending", WAITING)]


def test_new_commits_reset_the_gate() -> None:
    gh = FakeGitHub()
    assert guard(gh, _event("synchronize"), REQUIRED, "run") is False
    assert gh.posted == [(SHA, "pending", WAITING)]


def test_an_edit_without_a_base_change_changes_nothing() -> None:
    gh = FakeGitHub()
    assert guard(gh, _event("edited"), REQUIRED, "run") is False
    assert gh.posted == []


def test_a_base_change_resets_an_auto_green_gate() -> None:
    gh = FakeGitHub()
    gh.gates[SHA] = AUTO_SUCCESS
    event = _event("edited", changes={"base": {"ref": {"from": "main"}}})
    assert guard(gh, event, REQUIRED, "run") is False
    assert gh.posted == [(SHA, "pending", "automatic route: " + BASE_CHANGED)]


def test_a_base_change_puts_a_failed_tier1_back_on_top() -> None:
    gh = FakeGitHub()
    gh.gates[SHA] = AUTO_SUCCESS  # read just before revoke failed the gate
    gh.runs = [{**GREEN[0], "conclusion": "failure"}, GREEN[1]]
    assert (
        guard(
            gh,
            _event("edited", changes={"base": {"ref": {"from": "main"}}}),
            REQUIRED,
            "run",
        )
        is False
    )
    assert [state for _, state, _ in gh.posted] == ["pending", "failure"]


def test_a_base_change_does_not_hide_a_failed_gate() -> None:
    gh = FakeGitHub()
    gh.gates[SHA] = (
        "`check` failed on this commit"  # revoke's failure is not overwritten
    )
    assert (
        guard(
            gh,
            _event("edited", changes={"base": {"ref": {"from": "main"}}}),
            REQUIRED,
            "run",
        )
        is False
    )
    assert gh.posted == []


def test_a_title_or_body_edit_is_judged_again_for_the_linked_issue() -> None:
    gh = FakeGitHub()
    gh.gates[SHA] = AUTO_SUCCESS
    edit = _event("edited", changes={"title": {"from": "old"}})
    assert guard(gh, edit, REQUIRED, "run") is False
    assert gh.posted == []  # still links #3: the same green verdict is not posted again
    gh.pr["body"] = "Rewritten without a reference."
    assert (
        guard(
            gh, _event("edited", changes={"body": {"from": "Refs #3"}}), REQUIRED, "run"
        )
        is False
    )
    assert gh.posted[-1][1] == "pending"
    assert "the PR links no issue" in gh.posted[-1][2]
    assert gh.layer1[ISSUE][0] == "failure"


def test_hold_label_changes_hand_back_to_auto(autos: list[int]) -> None:
    gh = FakeGitHub()
    assert guard(gh, _event("unlabeled", label=HOLD), REQUIRED, "run") is False
    assert autos == [7]


def test_draft_and_ready_events_hand_back_to_auto(autos: list[int]) -> None:
    for action in ("converted_to_draft", "ready_for_review"):
        assert guard(FakeGitHub(), _event(action), REQUIRED, "run") is False
    assert autos == [7, 7]


def test_other_labels_are_ignored() -> None:
    gh = FakeGitHub()
    assert guard(gh, _event("labeled", label="bug"), REQUIRED, "run") is False
    assert gh.posted == []


# --- tier 1 ----------------------------------------------------------------------------------


def test_tier1_requires_every_run_of_a_name_to_pass() -> None:
    """``check`` comes from both ci.yml and rust.yml: a passing one must not hide a failing one."""
    both = [
        GREEN[0],
        {**GREEN[0], "conclusion": "failure", "started_at": "2"},
        GREEN[1],
    ]
    assert tier1_problems(both, REQUIRED) == ["`check` concluded failure"]
    # The masking case: the failing Rust `check` started first, the passing CI `check` later.
    masked = [
        {**GREEN[0], "conclusion": "failure", "started_at": "0"},
        GREEN[0],
        GREEN[1],
    ]
    assert tier1_problems(masked, REQUIRED) == ["`check` concluded failure"]
    assert tier1_problems(GREEN, REQUIRED) == []
    running = [
        GREEN[0],
        {**GREEN[0], "status": "in_progress", "conclusion": None},
        GREEN[1],
    ]
    assert tier1_problems(running, REQUIRED) == ["`check` is still in_progress"]


def test_skipped_runs_carry_no_verdict() -> None:
    """A draft's skipped runs stay on the head after it is marked ready; they must not block it."""
    skipped = [{**run, "conclusion": "skipped", "started_at": "0"} for run in GREEN]
    assert tier1_problems(skipped + GREEN, REQUIRED) == []
    assert tier1_problems(skipped, REQUIRED) == [
        "`check` has not run on this commit",
        "`hygiene` has not run on this commit",
    ]
    failed = {**GREEN[0], "conclusion": "failure", "started_at": "2"}
    assert tier1_problems(skipped + GREEN + [failed], REQUIRED) == [
        "`check` concluded failure"
    ]


def test_only_a_replaced_cancelled_run_is_left_out() -> None:
    """A concurrency-cancelled run must not block a later successful run on the same head.

    The latest run blocks: GitHub reports a job that hit its time limit as cancelled too
    (run 51113672914), and an earlier green run must not hide it.
    """
    green = [{**run, "workflow": "pr.yml", "workflow_run_id": 2} for run in GREEN]
    cancelled = [{**run, "conclusion": "cancelled"} for run in green]
    replaced = [{**run, "workflow_run_id": 1} for run in cancelled]
    timed_out = [{**run, "workflow_run_id": 3} for run in cancelled]
    blocked = ["`check` concluded cancelled", "`hygiene` concluded cancelled"]
    assert tier1_problems(replaced + green, REQUIRED) == []
    assert tier1_problems(green + timed_out, REQUIRED) == blocked
    assert tier1_problems(green + timed_out[:1], REQUIRED) == blocked[:1]
    assert tier1_problems(cancelled, REQUIRED) == blocked
    failed = {**GREEN[0], "conclusion": "failure", "started_at": "2"}
    assert tier1_problems(GREEN + [failed], REQUIRED) == [
        "`check` concluded failure"
    ]


def test_a_rerun_of_the_same_workflow_replaces_its_earlier_run() -> None:
    """Editing the PR body re-runs hygiene.yml on the same head; its pass replaces the failure."""
    hygiene = {**GREEN[1], "workflow": ".github/workflows/hygiene.yml"}
    failed = {**hygiene, "id": 1, "conclusion": "failure", "started_at": "1"}
    passed = {**hygiene, "id": 2, "started_at": "2"}
    assert tier1_problems([GREEN[0], failed, passed], REQUIRED) == []
    assert tier1_problems([GREEN[0], passed, failed], REQUIRED) == []
    # The other way round, the latest run's failure stands.
    later_failure = {**failed, "id": 3, "started_at": "3"}
    assert tier1_problems([GREEN[0], passed, later_failure], REQUIRED) == [
        "`hygiene` concluded failure"
    ]
    # A latest run that is running blocks until it ends.
    running = {
        **hygiene,
        "id": 4,
        "status": "in_progress",
        "conclusion": None,
        "started_at": "4",
    }
    assert tier1_problems([GREEN[0], failed, running], REQUIRED) == [
        "`hygiene` is still in_progress"
    ]


def test_the_newer_workflow_run_wins_whenever_its_job_started() -> None:
    """Tier 1 orders a workflow's runs as revoke does: by workflow run, not by job start."""
    hygiene = {**GREEN[1], "workflow": "hygiene.yml pull_request"}
    older = {
        **hygiene,
        "workflow_run_id": 10,
        "conclusion": "failure",
        "started_at": "5",
    }
    newer = {
        **hygiene,
        "workflow_run_id": 11,
        "started_at": "4",
    }  # its job started first
    assert tier1_problems([GREEN[0], older, newer], REQUIRED) == []


def test_a_queued_rerun_is_the_latest() -> None:
    """A queued run has no ``started_at`` yet; it must not lose to the older run it replaces."""
    hygiene = {**GREEN[1], "workflow": "hygiene.yml pull_request"}
    passed = {**hygiene, "id": 1, "started_at": "2026-10-22T16:00:00Z"}
    queued = {
        **hygiene,
        "id": 2,
        "status": "queued",
        "conclusion": None,
        "started_at": None,
    }
    assert tier1_problems([GREEN[0], passed, queued], REQUIRED) == [
        "`hygiene` is still queued"
    ]
    assert tier1_problems([GREEN[0], queued, passed], REQUIRED) == [
        "`hygiene` is still queued"
    ]


def test_a_queued_run_after_a_base_change_is_not_stale() -> None:
    gh = FakeGitHub()
    gh.base_changed = "2"
    queued = {**GREEN[1], "status": "queued", "conclusion": None, "started_at": None}
    gh.runs = [{**GREEN[0], "started_at": "3"}, queued]
    assert _reason(gh).endswith("`hygiene` is still queued")


def test_a_newer_run_of_one_workflow_does_not_hide_another_workflows_failure() -> None:
    """``check`` from rust.yml failed; a later ``check`` from ci.yml passing must not clear it."""
    rust = {
        **GREEN[0],
        "workflow": ".github/workflows/rust.yml",
        "conclusion": "failure",
    }
    ci = {**GREEN[0], "workflow": ".github/workflows/ci.yml", "started_at": "2"}
    assert tier1_problems([rust, ci, GREEN[1]], REQUIRED) == [
        "`check` concluded failure"
    ]


def test_runs_of_an_unknown_workflow_all_count() -> None:
    """Without the workflow (its lookup failed), no run replaces another: every one must pass."""
    failed = {**GREEN[1], "id": 1, "conclusion": "failure", "started_at": "1"}
    passed = {**GREEN[1], "id": 2, "started_at": "2"}
    assert tier1_problems([GREEN[0], failed, passed], REQUIRED) == [
        "`hygiene` concluded failure"
    ]


def test_check_runs_are_tagged_with_their_workflow(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The check suite of each run maps to the workflow run, whose path names the workflow."""

    class Api(GitHub):
        def __init__(self, runs_fail: bool | Exception = False) -> None:
            super().__init__("o/r", "t")
            self.runs_fail = runs_fail

        def call(self, method: str, path: str, body: Any = None) -> Any:
            if path.startswith(f"/commits/{SHA}/check-runs"):
                return {
                    "check_runs": [
                        {"name": "hygiene", "check_suite": {"id": 5}},
                        {"name": "other", "check_suite": {"id": 6}},
                    ],
                    "total_count": 2,
                }
            if path.startswith(f"/actions/runs?head_sha={SHA}"):
                if "page=1" not in path:
                    return {"workflow_runs": []}
                if isinstance(self.runs_fail, Exception):
                    raise self.runs_fail
                if self.runs_fail:
                    raise urllib.error.HTTPError(path, 500, "boom", Message(), None)
                return {
                    "workflow_runs": [
                        {
                            "id": 9,
                            "check_suite_id": 5,
                            "path": ".github/workflows/hygiene.yml",
                            "event": "pull_request",
                        }
                    ]
                }
            raise AssertionError(path)

    runs = Api().check_runs(SHA)
    assert [r.get("workflow") for r in runs] == [
        ".github/workflows/hygiene.yml pull_request",
        None,
    ]
    assert [r.get("workflow_run_id") for r in runs] == [9, None]
    assert [r.get("workflow") for r in Api(runs_fail=True).check_runs(SHA)] == [
        None,
        None,
    ]
    assert "every run counts" in capsys.readouterr().out
    # A network failure (not only an HTTP error) also leaves the runs untagged.
    for exc in (urllib.error.URLError("reset"), TimeoutError("slow")):
        assert [r.get("workflow") for r in Api(runs_fail=exc).check_runs(SHA)] == [
            None,
            None,
        ]
    # The sweep's budget still stops the job.
    with pytest.raises(BudgetSpent):
        Api(runs_fail=BudgetSpent("GET /actions/runs")).check_runs(SHA)


def test_a_missing_check_is_a_problem() -> None:
    assert tier1_problems([GREEN[0]], REQUIRED) == [
        "`hygiene` has not run on this commit"
    ]


# --- revoke ----------------------------------------------------------------------------------


def test_a_failed_tier1_run_revokes_the_gate_and_others_do_not() -> None:
    gh = FakeGitHub()
    revoke(gh, SHA, "PR hygiene", "failure", "run")
    revoke(gh, SHA, "CI", "skipped", "run")
    assert [state for _, state, _ in gh.posted] == ["failure"]
    assert gh.posted[0][2] == "PR hygiene concluded failure; fix it and push"
    gh = FakeGitHub()
    revoke(gh, SHA, "CI", "success", "run")
    assert gh.posted == []


def test_a_cancelled_run_revokes_the_gate_until_a_newer_one_passes() -> None:
    """A job that hit its time limit cancels its run; an earlier green run must not hide it."""
    ci = {"path": ".github/workflows/pr.yml", "event": "pull_request"}
    ci["status"] = "completed"
    passed = {**ci, "conclusion": "success"}
    cancelled = {**ci, "id": 11, "conclusion": "cancelled"}
    gh = FakeGitHub()
    gh.workflow_run_list = [{**passed, "id": 10}, cancelled]
    revoke(gh, SHA, "CI", "cancelled", "run", run_id=11)
    assert [state for _, state, _ in gh.posted] == ["failure"]
    assert tier1_workflow_failed(gh, SHA)
    gh = FakeGitHub()
    gh.workflow_run_list = [cancelled, {**passed, "id": 12}]
    revoke(gh, SHA, "CI", "cancelled", "run", run_id=11)
    assert gh.posted == []
    assert not tier1_workflow_failed(gh, SHA)


def test_a_tier1_rerun_resets_the_gate_while_it_runs() -> None:
    gh = FakeGitHub()
    revoke(gh, SHA, "CI", "in_progress", "run")
    assert gh.posted == [(SHA, "pending", "CI is running again")]


# --- the automatic route ---------------------------------------------------------------------


def test_green_tier1_passes_the_gate() -> None:
    gh = FakeGitHub()
    assert _state(gh) == "success"
    assert gh.posted[0] == (SHA, "success", AUTO_SUCCESS)


def test_a_shared_head_keeps_the_gate_pending() -> None:
    gh = FakeGitHub()
    gh.heads = [7, 9]
    assert "open PR #9" in _reason(gh)


def test_hold_draft_and_conflicts_close_the_route() -> None:
    gh = FakeGitHub()
    gh.pr["labels"] = [{"name": HOLD}]
    assert "on `pr/hold`" in _reason(gh)
    gh = FakeGitHub()
    gh.pr["draft"] = True
    assert _state(gh) == "pending"
    gh = FakeGitHub()
    gh.pr["mergeable"] = False
    assert _state(gh) == "pending"


def test_revoke_skips_a_run_a_newer_run_of_its_workflow_replaced() -> None:
    """An old failed run finishing after its re-run must not re-fail the gate auto greened."""
    hygiene = {"path": ".github/workflows/hygiene.yml", "event": "pull_request"}
    done = {"status": "completed", "conclusion": "success"}
    gh = FakeGitHub()
    gh.workflow_run_list = [{**hygiene, "id": 10}, {**hygiene, "id": 11, **done}]
    revoke(gh, SHA, "PR hygiene", "failure", "run", run_id=10)
    assert gh.posted == []
    # The newest run's failure stands, and so does one from another workflow or trigger.
    revoke(gh, SHA, "PR hygiene", "failure", "run", run_id=11)
    gh.workflow_run_list += [{**hygiene, "id": 12, "event": "push"}]
    revoke(gh, SHA, "PR hygiene", "failure", "run", run_id=11)
    assert [state for _, state, _ in gh.posted] == ["failure", "failure"]
    # Only a newer run that passed replaces the failure: one that was cancelled or skipped did
    # not pass, and one still running may not (its success re-greens the gate).
    gh = FakeGitHub()
    for later in ("cancelled", "skipped", "failure", None):
        gh.posted.clear()
        gh.workflow_run_list = [
            {**hygiene, "id": 10},
            {
                **hygiene,
                "id": 11,
                "status": "completed" if later else "in_progress",
                "conclusion": later,
            },
        ]
        revoke(gh, SHA, "PR hygiene", "failure", "run", run_id=10)
        assert len(gh.posted) == 1, later
    # Without the runs (a failed lookup, or no run id) the failure stands: fail closed.
    gh = FakeGitHub()
    gh.workflow_run_fail = True
    revoke(gh, SHA, "PR hygiene", "failure", "run", run_id=10)
    revoke(gh, SHA, "PR hygiene", "failure", "run")
    assert [state for _, state, _ in gh.posted] == ["failure", "failure"]


def test_a_failed_tier1_leaves_the_gate_to_revoke_and_a_running_one_waits() -> None:
    gh = FakeGitHub()
    gh.runs = [GREEN[0], {**GREEN[1], "conclusion": "failure"}]
    assert _state(gh) == "none"
    gh = FakeGitHub()
    gh.runs = [GREEN[0], {**GREEN[1], "status": "in_progress"}]
    assert _state(gh) == "pending"


def test_auto_for_a_sha_needs_exactly_one_open_pr() -> None:
    gh = FakeGitHub()
    auto_for_sha(gh, SHA, REQUIRED, "run")
    assert gh.posted[-1][1] == "success"
    gh = FakeGitHub()
    gh.heads = [7, 9]
    auto_for_sha(gh, SHA, REQUIRED, "run")
    assert gh.posted == []


def test_hold_label_changes_re_evaluate_the_route() -> None:
    gh = FakeGitHub()
    assert guard(gh, _event("unlabeled", label=HOLD), REQUIRED, "run") is False
    assert gh.posted[-1][1] == "success"


def test_draft_conversions_re_evaluate_the_route() -> None:
    gh = FakeGitHub()
    gh.pr["draft"] = True
    assert guard(gh, _event("converted_to_draft"), REQUIRED, "run") is False
    assert gh.posted[-1][1:] == ("pending", "automatic route: the PR is a draft")


def test_a_base_change_makes_earlier_evidence_stale() -> None:
    gh = FakeGitHub()
    gh.base_changed = "2"  # after the check runs started ("1")
    assert "before the PR's base changed" in _reason(gh)
    gh = FakeGitHub()
    gh.base_changed = "0"
    assert _state(gh) == "success"


def test_a_rerun_after_a_base_change_clears_the_stale_evidence() -> None:
    """Re-running each workflow on the head counts, though the earlier runs stay listed.

    The review is a separate rule: one submitted before the base change is stale until the
    review runs again.
    """
    gh = FakeGitHub()
    gh.base_changed = "2026-10-20T04:10:00Z"  # after REVIEWED_AT
    old = [
        {
            **run,
            "workflow": f"{run['name']}.yml",
            "id": 1,
            "started_at": "2026-10-20T03:00:00Z",
        }
        for run in GREEN
    ]
    new = [{**run, "started_at": "2026-10-20T04:20:00Z", "id": 2} for run in old]
    gh.runs = old
    assert "before the PR's base changed" in _reason(gh)
    gh.runs = old + new
    assert "predates the PR's base change" in _reason(gh)
    gh.review_list = [{**REVIEW, "submitted_at": "2026-10-20T04:30:00Z"}]
    gh.review_run_list = [{**REVIEW_RUN, "created_at": "2026-10-20T04:24:00Z"}]
    gh.review_job_of = {
        11: [
            {
                **REVIEW_JOB,
                "started_at": "2026-10-20T04:25:00Z",
                "completed_at": "2026-10-20T04:31:00Z",
            }
        ]
    }
    gh.posted.clear()
    assert _state(gh) == "success"


# --- the write is checked after it lands -----------------------------------------------------


def test_a_change_that_lands_after_the_success_write_is_repaired() -> None:
    for later in (
        {"draft": True},
        {"labels": [{"name": HOLD}]},
        {"mergeable": False},
    ):
        gh = FakeGitHub()
        gh.later, gh.later_from = later, 3
        auto(gh, 7, REQUIRED, "run")
        assert [state for _, state, _ in gh.posted] == ["success", "pending"], later
        assert CHANGED in gh.posted[-1][2]


def test_recomputed_mergeability_is_judged_again_instead_of_left_pending() -> None:
    """A base move makes `mergeable` null after the write; no event ends that."""
    gh = FakeGitHub()
    gh.later, gh.later_from = {"mergeable": None}, 3
    gh.recovers_after = 2  # the re-judgement's read sees it computed again
    auto(gh, 7, REQUIRED, "run")
    assert [state for _, state, _ in gh.posted] == ["success", "pending", "success"]


def test_mergeability_that_stays_unknown_gives_up_after_the_re_judgements() -> None:
    gh = FakeGitHub()
    gh.later, gh.later_from = {"mergeable": None}, 3
    auto(gh, 7, REQUIRED, "run")
    states = [state for _, state, _ in gh.posted]
    assert states[-1] == "pending"
    assert "merges cleanly" in gh.posted[-1][2]  # fail closed, with the reason
    assert len(states) <= 2 * (ci_gate.REJUDGES + 1)


def test_a_sweep_never_re_judges() -> None:
    gh = FakeGitHub()
    gh.later, gh.later_from = {"mergeable": None}, 3
    auto(gh, 7, REQUIRED, "run", wait=False)
    assert [state for _, state, _ in gh.posted] == ["success", "pending"]


def test_a_retarget_while_auto_runs_posts_no_success() -> None:
    gh = FakeGitHub()
    gh.retarget_to = "release"
    auto(gh, 7, REQUIRED, "run")
    assert gh.posted == []


def test_a_label_or_draft_while_auto_runs_posts_no_success() -> None:
    for later in (
        {"labels": [{"name": HOLD}]},
        {"draft": True},
        {"state": "closed"},
    ):
        gh = FakeGitHub()
        gh.later = later
        auto(gh, 7, REQUIRED, "run")
        assert gh.posted == [], later


def test_a_conflict_seen_before_the_write_posts_no_success() -> None:
    gh = FakeGitHub()
    gh.later = {"mergeable": False}
    auto(gh, 7, REQUIRED, "run")
    assert gh.posted == []


class _OutOfTimeAfterWrite(FakeGitHub):
    """The sweep's time runs out right after the success write."""

    def pull(self, number: int, wait: bool = True) -> dict[str, Any]:
        if self.posted:
            raise BudgetSpent("GET /pulls/7")
        return super().pull(number, wait)


def test_a_success_that_cannot_be_re_checked_does_not_stand() -> None:
    gh = _OutOfTimeAfterWrite()
    gh.gates[SHA] = AUTO_PENDING + "a problem solved since"
    sweep(gh, REQUIRED, "run")
    assert [state for _, state, _ in gh.posted] == ["success", "pending"]
    assert UNCHECKED in gh.posted[-1][2]


class _ReadFailsAfterWrite(FakeGitHub):
    """GitHub fails the read that checks a success write."""

    def pull(self, number: int, wait: bool = True) -> dict[str, Any]:
        if self.posted:
            raise urllib.error.URLError("connection reset")
        return super().pull(number, wait)


def test_a_success_whose_check_fails_is_set_back_and_the_error_raised() -> None:
    gh = _ReadFailsAfterWrite()
    with pytest.raises(urllib.error.URLError):
        auto(gh, 7, REQUIRED, "run")
    assert [state for _, state, _ in gh.posted] == ["success", "pending"]


class _SecondPrOpensDuringWrite(FakeGitHub):
    """Another PR with the same head opens between the judged reads and the success write."""

    def open_pulls_with_head(self, sha: str) -> list[int]:
        return [7, 9] if self.posted else [7]


def test_a_shared_head_that_appears_during_the_write_is_repaired() -> None:
    gh = _SecondPrOpensDuringWrite()
    auto(gh, 7, REQUIRED, "run")
    assert [state for _, state, _ in gh.posted] == ["success", "pending"]
    assert "open PR #9" in gh.posted[-1][2]


def test_a_shared_head_is_repaired_even_when_this_pr_moved_on() -> None:
    gh = _SecondPrOpensDuringWrite()
    gh.later, gh.later_from = (
        {"head": {"sha": "c" * 40}},
        3,
    )  # a new commit lands after the write
    auto(gh, 7, REQUIRED, "run")
    assert [(sha, state) for sha, state, _ in gh.posted] == [
        (SHA, "success"),
        (SHA, "pending"),
    ]


class _HeadsReadFails(FakeGitHub):
    """GitHub fails the shared-head read that checks a success write."""

    def open_pulls_with_head(self, sha: str) -> list[int]:
        if self.posted:
            raise urllib.error.URLError("connection reset")
        return [7]


def test_a_failed_shared_head_check_sets_the_success_back() -> None:
    gh = _HeadsReadFails()
    with pytest.raises(urllib.error.URLError):
        auto(gh, 7, REQUIRED, "run")
    assert [state for _, state, _ in gh.posted] == ["success", "pending"]
    assert UNCHECKED in gh.posted[-1][2]


# --- the sweep -------------------------------------------------------------------------------


def test_the_sweep_re_checks_only_what_the_automatic_route_posted() -> None:
    gh = FakeGitHub()
    gh.gates[SHA] = AUTO_SUCCESS
    sweep(gh, REQUIRED, "run")
    assert gh.posted == []  # identical periodic evaluations are a no-op
    gh = FakeGitHub()
    gh.gates[SHA] = WAITING
    sweep(gh, REQUIRED, "run")
    assert gh.posted == []
    gh = FakeGitHub()
    gh.gates[SHA] = AUTO_PENDING + "a problem solved since"
    sweep(gh, REQUIRED, "run")  # nothing is wrong now
    assert gh.posted[-1][1] == "success"


def test_the_sweep_re_checks_a_tier1_failure() -> None:
    """A failure posted while the runs could not be read must not stick once tier 1 passes."""
    for failed in (
        "PR hygiene concluded failure; fix it and push",  # revoke
        "`hygiene` concluded failure; fix it and push",
    ):  # guard, on a base change
        gh = FakeGitHub()
        gh.gates[SHA] = failed
        sweep(gh, REQUIRED, "run")
        assert gh.posted[-1][1] == "success"
        gh = FakeGitHub()
        gh.gates[SHA] = failed
        gh.runs = [GREEN[0], {**GREEN[1], "conclusion": "failure"}]
        sweep(gh, REQUIRED, "run")
        assert gh.posted == []  # still failing: the failure stays


def test_the_sweep_keeps_a_tier1_failure_no_required_check_shows() -> None:
    """A workflow whose latest run failed keeps the gate failed, whatever its check runs say."""
    hygiene = {"path": ".github/workflows/hygiene.yml", "event": "pull_request"}
    rust = {"path": ".github/workflows/rust.yml", "event": "pull_request"}
    failed = "Rust concluded startup_failure; fix it and push"
    gh = FakeGitHub()
    gh.gates[SHA] = failed
    gh.workflow_run_list = [
        {**rust, "id": 3, "status": "completed", "conclusion": "startup_failure"}
    ]
    sweep(gh, REQUIRED, "run")
    assert gh.posted == []
    # Superseded by a run of the same workflow that passed: re-judged. One still queued or
    # running has no verdict yet, so the failure stays until it passes.
    for later, posted in (
        ({"status": "completed", "conclusion": "success"}, True),
        ({"status": "in_progress", "conclusion": None}, False),
        ({"status": "queued"}, False),
    ):
        gh = FakeGitHub()
        gh.gates[SHA] = failed
        gh.workflow_run_list = [
            {**rust, "id": 3, "status": "completed", "conclusion": "failure"},
            {**rust, "id": 4, **later},
            {**hygiene, "id": 5, "status": "completed", "conclusion": "success"},
        ]
        sweep(gh, REQUIRED, "run")
        assert gh.posted[-1][1] == "success" if posted else gh.posted == [], later
    # A cancelled newer run supersedes nothing; unreadable runs keep the failure.
    gh = FakeGitHub()
    gh.gates[SHA] = failed
    gh.workflow_run_list = [
        {**rust, "id": 3, "status": "completed", "conclusion": "failure"},
        {**rust, "id": 4, "status": "completed", "conclusion": "cancelled"},
    ]
    sweep(gh, REQUIRED, "run")
    gh.workflow_run_fail = True
    sweep(gh, REQUIRED, "run")
    assert gh.posted == []
    # The Gate's own pull_request_target runs are not tier 1.
    gh = FakeGitHub()
    gh.gates[SHA] = failed
    gh.workflow_run_list = [
        {
            "path": ".github/workflows/gate.yml",
            "event": "pull_request_target",
            "id": 6,
            "status": "completed",
            "conclusion": "failure",
        },
    ]
    sweep(gh, REQUIRED, "run")
    assert gh.posted[-1][1] == "success"


def test_the_sweep_re_checks_a_ready_prs_tier1_failure() -> None:
    """The maintainer route stuck on a tier-1 failure that a re-run cleared is re-judged too."""
    gh = FakeGitHub({"labels": [{"name": LABEL}]})
    gh.gates[SHA] = f"`{LABEL}`: `hygiene` concluded failure"
    sweep(gh, REQUIRED, "run")
    assert gh.posted[-1][1:] == ("success", OVERRIDE_SUCCESS)
    gh = FakeGitHub({"labels": [{"name": LABEL}]})
    gh.gates[SHA] = (
        f"`{LABEL}`: only a maintainer may add it"  # its events re-judge the rest
    )
    sweep(gh, REQUIRED, "run")
    assert gh.posted == []


def test_the_sweep_leaves_an_uncomputed_mergeable_for_the_next_sweep() -> None:
    gh = FakeGitHub()
    gh.gates[SHA] = AUTO_SUCCESS
    gh.pr["mergeable"] = None
    sweep(gh, REQUIRED, "run")
    assert gh.waits == [False]
    assert gh.posted == []  # no 30 s wait, and nothing else is wrong: left as it is
    auto(gh, 7, REQUIRED, "run")  # an event-driven run still waits and then says why
    assert gh.waits[1] is True
    assert gh.posted[-1][1] == "pending"


def test_an_uncomputed_mergeable_still_fails_closed_on_other_problems() -> None:
    gh = FakeGitHub()
    gh.gates[SHA] = AUTO_SUCCESS
    gh.pr["mergeable"] = None
    gh.pr["labels"] = [{"name": HOLD}]  # a hold while GitHub recomputes mergeability
    sweep(gh, REQUIRED, "run")
    assert gh.posted[-1][1] == "pending"
    assert "pr/hold" in gh.posted[-1][2]


def test_the_sweep_stops_when_its_budget_is_spent() -> None:
    gh = FakeGitHub()
    gh.gates[SHA] = AUTO_PENDING + "a problem"
    sweep(gh, REQUIRED, "run", budget_s=0)
    assert gh.posted == []


class _SlowGitHub(FakeGitHub):
    """A sweep whose time runs out in the middle of a PR (or while listing them)."""

    def __init__(self, listing: bool = False) -> None:
        super().__init__()
        self.listing = listing

    def open_pulls(self) -> list[dict[str, Any]]:
        assert self.deadline is not None  # the listing runs under the deadline
        if self.listing:
            raise BudgetSpent("GET /pulls")
        return super().open_pulls()

    def gate_description(self, sha: str) -> str:
        raise BudgetSpent("GET /commits/x/status")


def test_a_sweep_that_runs_out_stops_cleanly() -> None:
    for listing in (False, True):
        gh = _SlowGitHub(listing)
        sweep(gh, REQUIRED, "run")
        assert gh.posted == []
        assert gh.deadline is None


class _ManyPulls(FakeGitHub):
    """Three open PRs; records the order the sweep looks at them."""

    def __init__(self) -> None:
        super().__init__()
        self.seen: list[str] = []

    def open_pulls(self) -> list[dict[str, Any]]:
        return [{"number": n, "labels": [], "head": {"sha": str(n)}} for n in (9, 7, 8)]

    def gate_description(self, sha: str) -> str:
        self.seen.append(sha)
        return ""


def test_the_sweep_starts_one_pr_further_each_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    orders = []
    for slot in (0, 1, 2, 3):
        monkeypatch.setattr(time, "time", lambda slot=slot: slot * SWEEP_SLOT_S + 5.0)
        gh = _ManyPulls()
        sweep(gh, REQUIRED, "run")
        orders.append(gh.seen)
    assert orders == [
        ["7", "8", "9"],
        ["8", "9", "7"],
        ["9", "7", "8"],
        ["7", "8", "9"],
    ]


# --- the client's timeouts and budget --------------------------------------------------------


def test_an_http_error_near_the_deadline_stays_an_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refused(*args: Any, **kwargs: Any) -> Any:
        raise urllib.error.HTTPError("u", 502, "bad gateway", Message(), None)

    monkeypatch.setattr(urllib.request, "urlopen", refused)
    gh = GitHub("o/r", "t")
    gh.deadline = time.monotonic() + 0.5
    with pytest.raises(urllib.error.HTTPError):
        gh.call("GET", "/pulls/7")


class _Flaky:
    """``urlopen`` that answers ``codes`` as HTTP errors in turn, then 200 with ``[]``."""

    def __init__(self, *codes: int) -> None:
        self.codes = list(codes)
        self.sent: list[str] = []

    def __call__(self, request: urllib.request.Request, timeout: float) -> Any:
        self.sent.append(f"{request.get_method()} {request.full_url}")
        if self.codes:
            code = self.codes.pop(0)
            raise urllib.error.HTTPError("u", code, "error", Message(), None)
        return io.BytesIO(b"[]")


@pytest.mark.parametrize("code", [429, 500, 502, 503, 504])
def test_a_transient_server_error_is_retried(
    monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    flaky = _Flaky(code)  # run 39808716894: a 500, then 200 a minute later
    monkeypatch.setattr(urllib.request, "urlopen", flaky)
    assert GitHub("o/r", "t").open_pulls_with_head(SHA) == []
    assert len(flaky.sent) == 2


def test_a_fork_prs_head_is_found_among_the_open_prs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # #191: `/commits/{sha}/pulls` lists nothing for a head that lives only in a fork, so the
    # run that followed its checks found no PR and dispatched no review.
    sent: list[str] = []
    pulls = [
        {"number": 191, "state": "open", "head": {"sha": SHA}},
        {"number": 194, "state": "open", "head": {"sha": "c" * 40}},
    ]

    def urlopen(request: urllib.request.Request, timeout: float) -> Any:
        sent.append(request.full_url)
        return io.BytesIO(json.dumps(pulls).encode())

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    assert GitHub("o/r", "t").open_pulls_with_head(SHA) == [191]
    assert len(sent) == 1 and "/pulls?state=open" in sent[0]
    assert "/commits/" not in sent[0]


def test_a_server_error_that_persists_stays_an_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    flaky = _Flaky(*[500] * (CALL_RETRIES + 1))
    monkeypatch.setattr(urllib.request, "urlopen", flaky)
    with pytest.raises(urllib.error.HTTPError):
        GitHub("o/r", "t").call("GET", "/pulls/7")
    assert len(flaky.sent) == CALL_RETRIES + 1


def test_a_client_error_is_not_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    flaky = _Flaky(404)
    monkeypatch.setattr(urllib.request, "urlopen", flaky)
    with pytest.raises(urllib.error.HTTPError):
        GitHub("o/r", "t").call("GET", "/pulls/7")
    assert len(flaky.sent) == 1


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/issues/7/comments", {"body": "hi"}),  # a second comment
        (
            f"/actions/workflows/{REVIEW_WORKFLOW}/dispatches",
            {"ref": "main"},
        ),  # a second run
        ("/actions/runs/11/rerun", None),
    ],
)
def test_a_write_that_is_not_idempotent_is_not_retried(
    monkeypatch: pytest.MonkeyPatch, path: str, body: Any
) -> None:
    flaky = _Flaky(502)  # a 502 may follow a write that landed
    monkeypatch.setattr(urllib.request, "urlopen", flaky)
    with pytest.raises(urllib.error.HTTPError):
        GitHub("o/r", "t").call("POST", path, body)
    assert len(flaky.sent) == 1


def test_idempotent_writes_are_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    gh = GitHub("o/r", "t")
    for write in (
        lambda: gh.status(SHA, "pending", "automatic route: a problem"),
        lambda: gh.remove_label(7),
        lambda: gh.call(
            "POST", "https://api.github.com/graphql", {"query": "{viewer{login}}"}
        ),
    ):
        flaky = _Flaky(500)
        monkeypatch.setattr(urllib.request, "urlopen", flaky)
        write()
        assert len(flaky.sent) == 2


def test_a_retry_never_waits_past_the_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    flaky = _Flaky(500, 500)
    monkeypatch.setattr(urllib.request, "urlopen", flaky)
    gh = GitHub("o/r", "t")
    gh.deadline = time.monotonic() + RETRY_BACKOFF_S / 2  # no time for the pause
    with pytest.raises(urllib.error.HTTPError):
        gh.call("GET", "/pulls/7")
    assert len(flaky.sent) == 1
    # A fail-closed write after the deadline still lands once, but is not retried: 150 + 10 < 180.
    gh.deadline = time.monotonic() - 1
    with pytest.raises(urllib.error.HTTPError):
        gh.status(SHA, "pending", "automatic route: a problem")
    assert len(flaky.sent) == 2


def test_a_graphql_read_is_bounded_by_the_deadline() -> None:
    gh = GitHub("o/r", "t")
    gh.deadline = time.monotonic() - 1
    with pytest.raises(BudgetSpent):
        gh.call("POST", "https://api.github.com/graphql", {"query": "{viewer{login}}"})


def test_a_status_write_lands_after_the_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[tuple[str, float]] = []

    class Answer:
        def __enter__(self) -> Self:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def read(self) -> bytes:
            return b""

    def urlopen(request: urllib.request.Request, timeout: float) -> Answer:
        sent.append((request.get_method(), timeout))
        return Answer()

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    gh = GitHub("o/r", "t")
    gh.deadline = time.monotonic() - 1  # reads are refused ...
    gh.status(
        SHA, "pending", "automatic route: a problem"
    )  # ... a fail-closed write is not
    assert sent == [("POST", 10.0)]
    with pytest.raises(BudgetSpent):  # success is held: it would land unverified
        gh.status(SHA, "success", AUTO_SUCCESS)
    assert sent == [("POST", 10.0)]


def test_a_clipped_call_that_times_out_is_the_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def slow(*args: Any, **kwargs: Any) -> Any:
        raise TimeoutError("timed out")

    monkeypatch.setattr(urllib.request, "urlopen", slow)
    gh = GitHub("o/r", "t")
    gh.deadline = time.monotonic() + 0.5  # the call is clipped and runs out
    with pytest.raises(BudgetSpent):
        gh.call("GET", "/pulls/7")
    gh.deadline = time.monotonic() + 60  # time left: a real failure stays one
    with pytest.raises(TimeoutError):
        gh.call("GET", "/pulls/7")


def test_no_api_call_is_made_after_the_deadline() -> None:
    gh = GitHub("o/r", "t")
    gh.deadline = time.monotonic() - 1
    with pytest.raises(BudgetSpent):
        gh.call("GET", "/pulls/7")


# --- the AI review (ADR-0005) ----------------------------------------------------------------


def _ledger(*findings: tuple[str, ...]) -> str:
    """A reviewer ledger marker holding ``findings`` as (id, status[, severity]).

    The severity defaults to ``medium`` (P2).
    """
    state = {
        "findings": [
            {"id": f[0], "status": f[1], "severity": f[2] if len(f) > 2 else "medium"}
            for f in findings
        ]
    }
    packed = base64.urlsafe_b64encode(
        zlib.compress(json.dumps(state).encode())
    ).decode()
    return f"<!-- opencode-review:state={packed.rstrip('=')} -->"


def test_a_clean_review_of_the_head_passes_the_gate() -> None:
    gh = FakeGitHub()
    assert _state(gh) == "success"
    assert gh.posted[0][2] == AUTO_SUCCESS
    assert gh.dispatched == []


def test_green_tier1_without_a_review_dispatches_one_and_waits() -> None:
    gh = FakeGitHub()
    gh.review_list, gh.review_run_list = [], []
    assert _reason(gh) == f"{AUTO_PENDING}{NO_REVIEW}; review requested"
    assert gh.dispatched == [(7, SHA)]


def test_no_review_is_dispatched_before_tier1_passes() -> None:
    gh = FakeGitHub()
    gh.review_list, gh.review_run_list = [], []
    gh.runs = [GREEN[0], {**GREEN[1], "status": "in_progress", "conclusion": None}]
    assert _state(gh) == "pending"
    assert gh.dispatched == []


def test_a_draft_gets_no_review() -> None:
    gh = FakeGitHub({"draft": True})
    gh.review_list, gh.review_run_list = [], []
    assert _state(gh) == "pending"
    assert gh.dispatched == []


def test_an_outsiders_pr_gets_no_review_and_waits_for_a_maintainer() -> None:
    gh = FakeGitHub({"author_association": "CONTRIBUTOR"})
    gh.review_list, gh.review_run_list = [], []
    assert _reason(gh) == f"{AUTO_PENDING}{UNTRUSTED}"
    assert gh.dispatched == []


def test_an_outsiders_asset_only_pr_needs_ready_after_ci() -> None:
    gh = FakeGitHub({"author_association": "CONTRIBUTOR"})
    gh.review_list, gh.review_run_list = [], []
    gh.paths = ["docs/assets/room-flow.png"]
    assert _reason(gh) == f"{AUTO_PENDING}{UNTRUSTED}"
    assert gh.dispatched == []


def test_a_running_review_is_not_dispatched_again() -> None:
    gh = FakeGitHub()
    gh.review_list = []
    gh.review_run_list = [{**REVIEW_RUN, "status": "in_progress", "conclusion": None}]
    assert _reason(gh) == f"{AUTO_PENDING}{NO_REVIEW}; review running"
    assert gh.dispatched == []


def test_blocking_findings_keep_the_gate_pending() -> None:
    gh = FakeGitHub()
    body = f"{REVIEW_HEADING}\n\n**Verdict: ❌ 2 blocking findings.**\n\n{MARK}"
    gh.review_list = [{**REVIEW, "body": body}]
    assert "has blocking findings" in _reason(gh)


def test_the_verdict_counts_only_on_its_own_line() -> None:
    gh = FakeGitHub()
    body = f"{REVIEW_HEADING}\n\nSummary.\n\n{REVIEW_CLEAN}\n\n{MARK}"
    gh.review_list = [{**REVIEW, "body": body}]
    assert "has blocking findings" in _reason(gh)


def test_a_review_no_run_vouches_for_is_reviewed_again_forced() -> None:
    """#95 F6: a review from a nameless pre-#94 run is ignored, and a forced review replaces it."""
    gh = FakeGitHub()
    gh.review_run_list = []  # the run that posted it is named "OpenCode review of"
    assert _reason(gh) == f"{AUTO_PENDING}{UNATTRIBUTED}; review requested"
    assert gh.dispatched == [(7, SHA)] and gh.forced == [True]
    # a fresh review is not forced
    gh = FakeGitHub()
    gh.review_list, gh.review_run_list = [], []
    _reason(gh)
    assert gh.forced == [False]


def test_a_forced_review_that_left_no_review_is_re_run_by_the_sweep() -> None:
    """#95 F7: the forced run exists but started after the old review, and posted nothing."""
    gh = FakeGitHub()
    after = (
        "2026-10-20T04:30:00Z"  # created after REVIEWED_AT; it ended long before now
    )
    gh.review_run_list = [{**REVIEW_RUN, "created_at": after, "run_started_at": after}]
    gh.review_job_of = {
        11: [{**REVIEW_JOB, "started_at": after, "completed_at": after}]
    }
    auto(gh, 7, REQUIRED, "run", wait=False)
    assert gh.reran == ["/actions/runs/11/rerun"]
    assert gh.posted[-1][2] == f"{AUTO_PENDING}{UNATTRIBUTED}; review re-run (2/3)"
    assert gh.dispatched == []  # the run exists: it is re-run, not dispatched again


def test_a_review_of_another_commit_or_by_someone_else_does_not_count() -> None:
    gh = FakeGitHub()
    gh.review_list = [
        {**REVIEW, "body": CLEAN.replace(SHA, OLD)},
        {**REVIEW, "user": {"login": "dev"}},
    ]
    assert NO_REVIEW in _reason(gh)


def test_a_review_outside_mains_review_run_does_not_count() -> None:
    gh = FakeGitHub()
    gh.review_list = [{**REVIEW, "submitted_at": "2026-10-20T05:00:00Z"}]
    assert "did not come from main's review workflow" in _reason(gh)
    gh = FakeGitHub()
    gh.review_job_of = {11: [{**REVIEW_JOB, "conclusion": "failure"}]}
    assert "did not come from main's review workflow" in _reason(gh)
    gh = FakeGitHub()
    gh.review_job_of = {}  # a run with no review job yet
    assert "did not come from main's review workflow" in _reason(gh)


def test_review_jobs_are_read_only_when_they_can_decide() -> None:
    """A blocking review needs no job; a run that started after the review cannot have posted it."""
    gh = FakeGitHub()
    body = f"{REVIEW_HEADING}\n\n**Verdict: ❌ 1 blocking finding.**\n\n{MARK}"
    gh.review_list = [{**REVIEW, "body": body}]
    _reason(gh)
    assert gh.job_reads == []
    gh = FakeGitHub()
    later = {**REVIEW_RUN, "id": 12, "created_at": "2026-10-20T05:00:00Z"}
    gh.review_run_list = [later, dict(REVIEW_RUN)]
    assert _state(gh) == "success"
    assert gh.job_reads == [11]


def test_a_re_run_does_not_hide_the_review_an_earlier_attempt_posted() -> None:
    """#95 F5: the latest attempt's job started after the review; the first attempt's posted it."""
    gh = FakeGitHub()
    six = "2026-10-20T06:00:00Z"  # a re-run moves the run's run_started_at; created_at stays
    rerun = {**REVIEW_JOB, "started_at": six, "completed_at": "2026-10-20T06:01:00Z"}
    gh.review_run_list = [{**REVIEW_RUN, "run_attempt": 2, "run_started_at": six}]
    gh.review_job_of = {11: [dict(REVIEW_JOB), rerun]}
    assert _state(gh) == "success"


def test_a_review_counts_while_its_run_is_still_going() -> None:
    """#94: wake-gate re-judges the PR from inside the review run, which has not ended yet."""
    gh = FakeGitHub()
    gh.review_run_list = [
        {
            **REVIEW_RUN,
            "status": "in_progress",
            "conclusion": None,
            "updated_at": REVIEWED_AT,
        }
    ]
    assert _state(gh) == "success"
    assert gh.dispatched == []


def test_a_review_older_than_a_base_change_does_not_count() -> None:
    gh = FakeGitHub()
    gh.runs = [{**run, "started_at": "2026-10-20T05:00:00Z"} for run in GREEN]
    gh.base_changed = "2026-10-20T04:30:00Z"
    assert "predates the PR's base change" in _reason(gh)


def test_asset_only_prs_need_no_review_but_docs_do() -> None:
    gh = FakeGitHub()
    gh.review_list, gh.review_run_list = [], []
    gh.paths = ["docs/assets/room-flow.png"]
    assert _state(gh) == "success"
    gh = FakeGitHub()
    gh.review_list, gh.review_run_list = [], []
    gh.paths = ["docs/assets/room-flow.png", "docs/modules/teamup-api.md"]
    assert _state(gh) == "pending"
    assert gh.dispatched == [(7, SHA)]


POLICY = ci_gate.load_policy()


def _entry(
    name: str, status: str = "modified", patch: str = "", old: str = ""
) -> dict[str, Any]:
    entry = {"filename": name, "status": status, "patch": patch}
    if old:
        entry["previous_filename"] = old
    return entry


def test_layer_one_passes_ordinary_code() -> None:
    entries = [
        _entry("server/src/teamup_server/gateway.py"),
        _entry("tests/integration/test_loop.py"),
    ]
    assert ci_gate.routing_problems(entries, POLICY) == []


@pytest.mark.parametrize(
    "path",
    [
        ".github/workflows/pr.yml",
        "scripts/ci/gate.py",
        "AGENTS.md",
        "docs/protocols/README.md",
        "uv.lock",
        "client/shared/pyproject.toml",
        "tests/test_boundaries.py",
        "tests/contract/backend_parity/run_matrix.py",
        "tests/contract/backend_parity/test_gate.py",
        "tests/contract/backend_parity/witness.py",
        "tests/contract/backend_parity/test_witness.py",
        "docs/ci/README.md",
    ],
)
def test_layer_one_holds_protected_paths(path: str) -> None:
    [problem] = ci_gate.routing_problems([_entry(path)], POLICY)
    assert problem.startswith("layer 1: protected path") and "`ready`" in problem


def test_layer_one_holds_a_rename_out_of_a_protected_path() -> None:
    entry = _entry("docs/notes.md", "renamed", old="docs/protocols/README.md")
    assert ci_gate.routing_problems([entry], POLICY)


def test_layer_one_holds_deleted_tests_but_not_moved_ones() -> None:
    old = "tests/integration/test_wake.py"
    [problem] = ci_gate.routing_problems([_entry(old, "removed")], POLICY)
    assert f"deletes test `{old}`" in problem
    moved = _entry("tests/server/src/teamup_server/test_wake.py", "renamed", old=old)
    assert ci_gate.routing_problems([moved], POLICY) == []
    hidden = _entry("tests/integration/wake_cases.py", "renamed", old=old)
    assert ci_gate.routing_problems([hidden], POLICY)
    misplaced = _entry("server/tests/test_wake.py", "renamed", old=old)
    assert ci_gate.routing_problems([misplaced], POLICY)


@pytest.mark.parametrize(
    "line",
    [
        "+@pytest.mark.skip(reason='flaky')",
        "+    pytest.xfail('later')",
        "+@pytest.mark.skipif(True, reason='x')",
        "+collect_ignore = ['test_x.py']",
    ],
)
def test_layer_one_holds_added_skips(line: str) -> None:
    patch = f"@@ -1 +1,2 @@\n def f():\n{line}"
    [problem] = ci_gate.routing_problems(
        [_entry("tests/client/shared/src/teamup_client/test_client.py", patch=patch)],
        POLICY,
    )
    assert "adds a skip or xfail" in problem


def test_layer_one_lets_skips_be_removed() -> None:
    patch = "@@ -1,2 +1 @@\n-@pytest.mark.skip(reason='flaky')\n def test_x():"
    assert (
        ci_gate.routing_problems(
            [_entry("tests/integration/test_loop.py", patch=patch)], POLICY
        )
        == []
    )


def test_layer_one_holds_huge_prs() -> None:
    entries = [_entry(f"server/src/f{i}.py") for i in range(300)]
    assert "300 files" in ci_gate.routing_problems(entries, POLICY)[0]


def test_a_protected_pr_still_gets_its_review_but_stays_pending() -> None:
    gh = FakeGitHub()
    gh.review_list, gh.review_run_list = [], []
    gh.paths = [".github/workflows/pr.yml"]
    assert _state(gh) == "pending"
    assert gh.dispatched == [
        (7, SHA)
    ]  # the owner reads the review before adding `ready`
    assert gh.posted[-1][2].startswith("automatic route: layer 1: protected path")


def test_open_findings_need_an_answer() -> None:
    def gh_with(comments: list[dict[str, Any]]) -> FakeGitHub:
        gh = FakeGitHub()
        ledger = _ledger(("F1", "open"), ("F2", "fixed"))
        gh.review_list = [{**REVIEW, "body": f"{CLEAN}\n{ledger}"}]
        gh.comment_list = comments
        return gh

    assert "1 unanswered P2 OpenCode finding(s): F1" in _reason(gh_with([]))
    by_author = {
        "user": {"login": "dev"},
        "created_at": "2026-10-20T04:10:00Z",
        "body": "F1: done",
    }
    assert _state(gh_with([by_author])) == "success"
    by_other = {**by_author, "user": {"login": "x"}}
    assert _state(gh_with([by_other])) == "pending"


def test_a_resolved_finding_thread_answers_it() -> None:
    gh = FakeGitHub()
    gh.review_list = [{**REVIEW, "body": CLEAN + "\n" + _ledger(("F1", "open"))}]
    gh.thread_list = [
        {
            "resolved": True,
            "author": REVIEW_AUTHOR,
            "body": "<!-- opencode-review:finding=F1 --> x",
            "replies": [],
        }
    ]
    assert _state(gh) == "success"


def test_a_broken_ledger_keeps_the_gate_pending() -> None:
    gh = FakeGitHub()
    gh.review_list = [
        {**REVIEW, "body": CLEAN + "\n<!-- opencode-review:state=AAAA -->"}
    ]
    assert "ledger is missing or invalid" in _reason(gh)


def test_the_sweep_re_runs_a_review_run_that_left_no_review() -> None:
    gh = FakeGitHub()
    ended = ci_gate._epoch(REVIEW_RUN["updated_at"])
    assert ended is not None
    pull = gh.pr
    assert request_review(gh, pull, sweeping=True, now=ended + 60) == ""  # too recent
    assert (
        request_review(gh, pull, sweeping=False, now=ended + 900) == ""
    )  # events never re-run
    assert (
        request_review(gh, pull, sweeping=True, now=ended + 900)
        == "review re-run (2/3)"
    )
    assert gh.reran == ["/actions/runs/11/rerun"]
    gh.review_run_list = [{**REVIEW_RUN, "run_attempt": 3}]
    assert (
        request_review(gh, pull, sweeping=True, now=ended + 900) == ""
    )  # attempts spent
    gh.review_run_list = [{**REVIEW_RUN, "conclusion": "cancelled"}]
    assert (
        request_review(gh, pull, sweeping=True, now=ended + 900) == ""
    )  # a newer head won


def test_a_model_written_concluded_is_not_a_tier1_failure() -> None:
    gh = FakeGitHub()
    gh.review_list = [
        {**REVIEW, "body": f"{REVIEW_HEADING}\n\n`check` concluded badly\n\n{MARK}"}
    ]
    assert _state(gh) == "pending"  # posted, not left to revoke


# --- the maintainer override `ready` ---------------------------------------------------------


def _ready_event(sender: str = "maintainer") -> dict[str, Any]:
    event = _event("labeled", label=LABEL, labels=(LABEL,))
    event["sender"] = {"login": sender}
    return event


def test_a_maintainers_ready_passes_without_the_review() -> None:
    gh = FakeGitHub({"labels": [{"name": LABEL}]})
    gh.review_list, gh.review_run_list = [], []
    assert guard(gh, _ready_event(), REQUIRED, "run") is False
    assert gh.posted == [(SHA, "success", OVERRIDE_SUCCESS)]
    assert gh.removed == 0
    assert gh.dispatched == []


def test_ready_from_a_non_maintainer_is_removed() -> None:
    gh = FakeGitHub({"labels": [{"name": LABEL}]})
    gh.review_list, gh.review_run_list = [], []
    assert guard(gh, _ready_event("dev"), REQUIRED, "run") is False
    assert gh.removed == 1
    assert "only a maintainer" in gh.comments[0]
    assert all(state != "success" for _, state, _ in gh.posted)
    assert gh.dispatched == [(7, SHA)]  # back on the automatic route


def test_ready_does_not_skip_tier1() -> None:
    gh = FakeGitHub({"labels": [{"name": LABEL}]})
    gh.runs = [GREEN[0], {**GREEN[1], "conclusion": "failure"}]
    assert guard(gh, _ready_event(), REQUIRED, "run") is False
    assert gh.removed == 1
    assert "`hygiene` concluded failure" in gh.comments[0]
    assert all(state != "success" for _, state, _ in gh.posted)


def test_new_commits_or_edits_remove_ready() -> None:
    for action in ("synchronize", "edited"):
        gh = FakeGitHub()
        assert guard(gh, _event(action, labels=(LABEL,)), REQUIRED, "run") is False
        assert gh.posted == [(SHA, "pending", WAITING)]
        assert gh.removed == 1
        assert "so the label was removed" in gh.comments[0]


def test_auto_on_a_ready_pr_re_judges_the_override() -> None:
    gh = FakeGitHub({"labels": [{"name": LABEL}]})
    gh.review_list, gh.review_run_list = [], []
    assert _state(gh) == "success"
    assert gh.posted[0][2] == OVERRIDE_SUCCESS
    assert _state(FakeGitHub({"labels": [{"name": LABEL}], "draft": True})) == "pending"


def test_removing_ready_hands_back_to_auto(autos: list[int]) -> None:
    assert (
        guard(FakeGitHub(), _event("unlabeled", label=LABEL), REQUIRED, "run") is False
    )
    assert autos == [7]


def test_the_sweep_leaves_a_ready_pr_alone() -> None:
    gh = FakeGitHub({"labels": [{"name": LABEL}]})
    gh.gates[SHA] = AUTO_SUCCESS
    sweep(gh, REQUIRED, "run")
    assert gh.posted == []


# --- layer-1 statuses (informational; merge-gate alone decides) --------------------------------

ROUTE, PROTECTED, LIMITS, ISSUE, FINDINGS = (
    "1 · PR Routing",
    "1 · Protected Changes",
    "1 · Automation Limits",
    "1 · Linked Issue",
    "3 · Review Findings",
)


def _l1(gh: FakeGitHub) -> dict[str, tuple[str, str]]:
    auto(gh, 7, REQUIRED, "run")
    return gh.layer1


def test_a_plain_pr_reports_the_automatic_route() -> None:
    gh = FakeGitHub()
    assert _l1(gh) == {
        ROUTE: ("success", "automatic route"),
        PROTECTED: ("success", "no protected path, deleted test or new skip/xfail"),
        LIMITS: ("success", "within the automation limits"),
        ISSUE: ("success", "links #3"),
        FINDINGS: ("success", "every finding is handled"),
    }
    assert {u for _c, u in gh.layer1_posts} == {"run"}


def test_one_judgement_reads_the_files_and_reviews_once() -> None:
    class Counting(FakeGitHub):
        def __init__(self) -> None:
            super().__init__()
            self.counts: dict[str, int] = {}

        def _count(self, name: str) -> None:
            self.counts[name] = self.counts.get(name, 0) + 1

        def file_entries(self, number: int) -> list[dict[str, Any]]:
            self._count("files")
            return super().file_entries(number)

        def reviews(self, number: int) -> list[dict[str, Any]]:
            self._count("reviews")
            return super().reviews(number)

    gh = Counting()
    gh.review_list = []  # no review yet: layer 1 also looks at the review runs
    _l1(gh)
    assert gh.counts == {"files": 1, "reviews": 1}
    assert gh.memo is None  # the next judgement reads afresh
    auto(gh, 7, REQUIRED, "run")
    assert gh.counts == {"files": 2, "reviews": 2}


def test_a_protected_path_fails_the_status_and_names_the_path() -> None:
    gh = FakeGitHub()
    gh.paths = [".github/ci/policy.json", "src/a.py"]
    got = _l1(gh)
    assert got[PROTECTED][0] == "failure"
    assert ".github/ci/policy.json" in got[PROTECTED][1]
    assert got[ROUTE][1].startswith("waits for the owner's `ready`: protected path")
    assert got[LIMITS][0] == "success"
    assert all(len(d) <= 140 for _s, d in got.values())


def test_a_deleted_test_and_an_added_skip_fail_the_status() -> None:
    gh = FakeGitHub()
    gh.entries = [{"filename": "tests/scripts/ci/test_x.py", "status": "removed"}]
    assert _l1(gh)[PROTECTED] == (
        "failure",
        "deletes test `tests/scripts/ci/test_x.py`",
    )
    gh = FakeGitHub()
    patch = "@@\n+@pytest.mark.skip\n"
    gh.entries = [
        {"filename": "tests/scripts/ci/test_y.py", "status": "modified", "patch": patch}
    ]
    got = _l1(gh)[PROTECTED]
    assert got[0] == "failure" and "tests/scripts/ci/test_y.py" in got[1]


def test_too_many_files_fail_the_limits_not_the_protected_status() -> None:
    gh = FakeGitHub()
    gh.entries = [{"filename": f"src/f{i}.py", "status": "added"} for i in range(300)]
    got = _l1(gh)
    assert got[LIMITS][0] == "failure" and "300 files" in got[LIMITS][1]
    assert got[PROTECTED][0] == "success"
    assert "waits for the owner's `ready`" in got[ROUTE][1]


@pytest.mark.parametrize("path", ["src/example.py", "docs/assets/a.png"])
def test_outside_approval_is_reported_without_failing_ci_diagnostics(path) -> None:
    gh = FakeGitHub({"author_association": "CONTRIBUTOR"})
    gh.paths = [path]
    statuses = _l1(gh)
    assert statuses[LIMITS] == ("success", "within the automation limits")
    assert statuses[FINDINGS][0] == "success"
    assert UNTRUSTED == (
        "Outside changes need `ready` unless admitted for automatic guide review."
    )
    assert statuses[ROUTE] == (
        "success",
        "outside contribution waits for a maintainer's `ready`",
    )


@pytest.mark.parametrize("labels", [[], [LABEL], [ci_gate.fork_policy.LABEL]])
@pytest.mark.parametrize("path", ["src/example.py", "docs/tutorials/a.md"])
def test_an_outside_pr_says_first_that_no_review_ran(path, labels) -> None:
    gh = FakeGitHub(
        {
            "author_association": "CONTRIBUTOR",
            "labels": [{"name": name} for name in labels],
        }
    )
    gh.entries = [{"filename": path, "status": "modified", "changes": 1}]
    gh.review_list = []
    state, text = _l1(gh)[FINDINGS]
    assert state == "success"  # a commit status has no neutral state
    assert text.startswith("No OpenCode review ran")
    # GitHub cuts at 140, which would drop the end of the sentence.
    assert text.endswith("not evidence of a review.") and len(text) <= 140


def test_only_an_outside_pr_says_that_no_review_ran() -> None:
    gh = FakeGitHub()
    assert "No OpenCode review ran" not in _l1(gh)[FINDINGS][1]
    gh = FakeGitHub()
    gh.review_list = []
    assert _l1(gh)[FINDINGS][0] == "pending"


@pytest.mark.parametrize("labels", [[], [LABEL]])
@pytest.mark.parametrize("state", ["success", "failure"])
def test_the_findings_status_of_an_outside_pr_never_decides_the_gate(
    monkeypatch, labels, state
) -> None:
    """``merge-gate`` is the same whatever the informational status says."""
    fields = {
        "author_association": "CONTRIBUTOR",
        "labels": [{"name": name} for name in labels],
    }
    plain, changed = FakeGitHub(fields), FakeGitHub(fields)
    plain.labeler = changed.labeler = "maintainer"
    auto(plain, 7, REQUIRED, "run")
    real = ci_gate.layer1_verdicts
    monkeypatch.setattr(
        ci_gate,
        "layer1_verdicts",
        lambda *args: {**real(*args), FINDINGS: (state, "another text")},
    )
    auto(changed, 7, REQUIRED, "run")
    assert changed.layer1[FINDINGS] == (state, "another text")
    assert changed.posted == plain.posted
    assert plain.posted[-1][1] == ("success" if labels else "pending")


def test_exhausted_review_reruns_fail_the_limits() -> None:
    gh = FakeGitHub()
    gh.review_list = []
    gh.review_run_list = [{**REVIEW_RUN, "run_attempt": ci_gate.REVIEW_RERUNS}]
    assert _l1(gh)[LIMITS][0] == "failure"
    assert "re-ran" in gh.layer1[LIMITS][1]
    gh = FakeGitHub()
    gh.review_list = []
    gh.review_run_list = [{**REVIEW_RUN, "run_attempt": 1}]
    assert _l1(gh)[LIMITS][0] == "success"


def test_a_draft_reports_layer_two_only() -> None:
    gh = FakeGitHub({"draft": True})
    assert _l1(gh)[ROUTE] == ("success", "draft: layer 2 only")


def test_a_valid_ready_passes_the_protected_status() -> None:
    gh = FakeGitHub({"labels": [{"name": LABEL}]})
    gh.paths = [".github/ci/policy.json"]
    gh.labeler = "maintainer"
    got = _l1(gh)
    assert got[PROTECTED][0] == "success"
    assert got[PROTECTED][1].startswith("passed by `ready`")
    assert got[ROUTE] == ("success", "owner route: `ready` accepted")


def test_a_ready_from_a_non_maintainer_does_not_pass_it() -> None:
    gh = FakeGitHub({"labels": [{"name": LABEL}]})
    gh.paths = [".github/ci/policy.json"]
    gh.labeler = "dev"
    assert _l1(gh)[PROTECTED][0] == "failure"


def test_unchanged_statuses_are_not_posted_again() -> None:
    gh = FakeGitHub()
    auto(gh, 7, REQUIRED, "run")
    first = len(gh.layer1_posts)
    assert first == 5
    auto(gh, 7, REQUIRED, "run")
    assert len(gh.layer1_posts) == first


def test_a_changed_verdict_is_posted_again_and_the_gate_is_untouched() -> None:
    plain, held = FakeGitHub(), FakeGitHub()
    held.paths = ["scripts/ci/gate.py", ".github/ci/policy.json"]
    auto(plain, 7, REQUIRED, "run")
    auto(held, 7, REQUIRED, "run")
    assert plain.posted[-1][1] == "success"
    assert held.posted[-1][1] == "pending"
    assert held.posted[-1][2].startswith(AUTO_PENDING)
    held.paths = ["src/a.py"]
    auto(held, 7, REQUIRED, "run")
    assert held.layer1[PROTECTED][0] == "success"
    assert held.posted[-1][1] == "success"


def test_the_guard_reports_layer_one_on_a_new_head() -> None:
    gh = FakeGitHub()
    gh.paths = [".github/ci/policy.json"]
    guard(gh, _event("synchronize"), REQUIRED, "run")
    assert [p[1] for p in gh.posted] == ["pending"]
    assert gh.layer1[PROTECTED][0] == "failure"


def test_a_failing_report_never_stops_the_gate() -> None:
    class Broken(FakeGitHub):
        def status_of(self, sha: str, context: str) -> tuple[str, str]:
            raise RuntimeError("statuses unreadable")

    gh = Broken()
    assert _state(gh) in {"success", "pending"}
    assert gh.layer1 == {}


# --- finding priorities and linked issues (docs/ci/README.md, "AI 审查发现") -------------------

REPLY = {"author": "dev", "body": "Fixed it in a follow-up."}


def _with_finding(status: str, severity: str, resolved: bool = False) -> FakeGitHub:
    gh = FakeGitHub()
    gh.review_list = [
        {**REVIEW, "body": CLEAN + "\n" + _ledger(("F1", status, severity))}
    ]
    gh.thread_list = [
        {
            "resolved": resolved,
            "author": REVIEW_AUTHOR,
            "body": "<!-- opencode-review:finding=F1 --> x",
            "replies": [REPLY],
        }
    ]
    return gh


def test_a_p0_or_p1_finding_is_not_closed_by_a_reply_or_a_resolved_thread() -> None:
    for severity, priority in (("critical", "P0"), ("high", "P1")):
        for status, resolved in (("open", False), ("open", True), ("dismissed", True)):
            gh = _with_finding(status, severity, resolved)
            assert _state(gh) == "pending"
            assert f"not fixed: F1 ({priority})" in gh.posted[-1][2]
            assert gh.layer1[FINDINGS][0] == "failure"


def test_a_p0_or_p1_finding_closes_once_the_reviewer_says_fixed_or_answered() -> None:
    for status in ("fixed", "answered", "gone"):
        gh = _with_finding(status, "critical")
        assert _state(gh) == "success"
        assert gh.layer1[FINDINGS] == ("success", "every finding is handled")


def test_severity_is_read_case_insensitively() -> None:
    assert _state(_with_finding("open", " Medium ")) == "success"
    assert "not fixed: F1 (P0)" in _reason(_with_finding("open", "CRITICAL"))


def test_an_unknown_severity_counts_as_p1() -> None:
    gh = _with_finding("open", "severe", resolved=True)
    assert _state(gh) == "pending"
    assert "not fixed: F1 (P1)" in gh.posted[-1][2]


def test_a_p2_finding_closes_with_a_reply_or_a_resolved_thread() -> None:
    assert _state(_with_finding("open", "medium")) == "success"
    gh = _with_finding("open", "medium", resolved=True)
    gh.thread_list[0]["replies"] = []
    assert _state(gh) == "success"
    gh = _with_finding("open", "medium")
    gh.thread_list[0]["replies"] = []
    assert _state(gh) == "pending"
    assert gh.layer1[FINDINGS] == ("failure", "1 unanswered P2 OpenCode finding(s): F1")


def test_findings_wait_for_the_review_of_the_head() -> None:
    gh = FakeGitHub()
    gh.review_list = []
    auto(gh, 7, REQUIRED, "run")
    assert gh.layer1[FINDINGS][0] == "pending"


def test_the_owners_ready_passes_an_unfixed_p0() -> None:
    gh = _with_finding("dismissed", "critical", resolved=True)
    gh.pr["labels"] = [{"name": LABEL}]
    assert _state(gh) == "success"
    assert gh.posted[-1][2] == OVERRIDE_SUCCESS
    assert gh.layer1[FINDINGS][0] == "success"
    assert gh.layer1[FINDINGS][1].startswith("passed by `ready`")


def _linked(body: str, title: str = "A change") -> FakeGitHub:
    gh = FakeGitHub({"body": body, "title": title})
    gh.issue_list = {3: {"number": 3}, 5: {"number": 5, "pull_request": {}}}
    return gh


def test_a_pr_without_a_linked_issue_waits() -> None:
    for body in ("", "No issue here.", "Builds on #5.", "See other/repo#3.", "&#3;"):
        gh = _linked(body)
        assert _state(gh) == "pending", body
        assert "the PR links no issue" in gh.posted[-1][2]
        assert gh.layer1[ISSUE][0] == "failure"
        assert gh.layer1[ROUTE][1].startswith("waits for a linked issue")


def test_any_reference_to_an_issue_links_it() -> None:
    for body, title in (
        ("Closes #3", "x"),
        ("Refs #3.", "x"),
        ("Second half of o/r#3", "x"),
        ("", "Fix the gate (#3)"),
        ("After #5, refs #3", "x"),
        ("关联#3", "x"),
    ):
        gh = _linked(body, title)
        assert _state(gh) == "success", (body, title)
        assert gh.layer1[ISSUE] == ("success", "links #3")


def test_the_owners_ready_passes_a_pr_without_an_issue() -> None:
    gh = _linked("")
    gh.pr["labels"] = [{"name": LABEL}]
    assert _state(gh) == "success"
    assert gh.layer1[ISSUE] == ("success", "no linked issue; passed by `ready`")


# --- check results beyond the first page (#968) ----------------------------------------------
#
# GitHub lists 100 check runs per page. A commit that is also the head of `main` carries
# more (every `Merge Queue` and `Issue claims` run adds results), so the required checks can
# sit on page two. These tests serve the check-runs endpoint page by page and let the real
# ``GitHub.check_runs`` read it; no request leaves the process.


def _filler(count: int, first: int = 0) -> list[dict[str, Any]]:
    """``count`` successful runs no gate requires."""
    return [
        {
            "name": f"filler-{i}",
            "id": 1000 + i,
            "status": "completed",
            "conclusion": "success",
            "started_at": "2026-12-30T00:00:00Z",
        }
        for i in range(first, first + count)
    ]


class PagedGitHub(FakeGitHub):
    """Serves ``/commits/{sha}/check-runs`` page by page; ``unreadable_from`` fails that page
    and every page after it. ``check_reads`` records each page the gate asked for.

    Like GitHub, it names the number of runs in ``total_count`` on every page. ``totals`` gives
    other numbers, and ``leave_out_total`` answers without the field."""

    def __init__(
        self,
        pages: list[list[dict[str, Any]]],
        unreadable_from: int | None = None,
        pull: dict[str, Any] | None = None,
        totals: list[Any] | None = None,
        leave_out_total: bool = False,
    ) -> None:
        super().__init__(pull)
        self.pages_of_runs = pages  # not `pages`: that name is the real GitHub method under test
        self.unreadable_from = unreadable_from
        self.check_reads: list[int] = []
        self.runs = [run for page in pages for run in page]
        # The ``total_count`` GitHub advertises on each page.
        self.totals = [len(self.runs)] if totals is None else totals
        self.leave_out_total = leave_out_total

    def check_runs(self, sha: str) -> list[dict[str, Any]]:
        return GitHub.check_runs(self, sha)  # the fetch under test, not the canned list

    def call(self, method: str, path: str, body: Any = None) -> Any:
        if not path.startswith(f"/commits/{SHA}/check-runs"):
            return super().call(method, path, body)
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)
        page = int(query.get("page", ["1"])[0])
        self.check_reads.append(page)
        if self.unreadable_from is not None and page >= self.unreadable_from:
            raise urllib.error.HTTPError(path, 500, "boom", Message(), None)
        answer: dict[str, Any] = {
            "check_runs": self.pages_of_runs[page - 1] if page <= len(self.pages_of_runs) else []
        }
        if not self.leave_out_total:
            answer["total_count"] = self.totals[min(page, len(self.totals)) - 1]
        return answer


def test_check_runs_read_every_page() -> None:
    gh = PagedGitHub([_filler(100), list(GREEN)])
    runs = gh.check_runs(SHA)
    assert sorted(r["name"] for r in runs if not r["name"].startswith("filler-")) == sorted(REQUIRED)
    assert len(runs) == 102
    assert gh.check_reads[0] == 1 and any(page > 1 for page in gh.check_reads)


def test_required_checks_that_passed_on_the_second_page_keep_ready() -> None:
    """The 24 checks of #968: all passed, all on page two. `ready` must stay."""
    required = [f"job-{i}" for i in range(24)]
    passed = [
        {"name": name, "status": "completed", "conclusion": "success", "started_at": "1"}
        for name in required
    ]
    gh = PagedGitHub([_filler(100), passed], pull={"labels": [{"name": LABEL}]})
    gh.review_list, gh.review_run_list = [], []
    assert guard(gh, _ready_event(), required, "run") is False
    assert gh.removed == 0
    assert gh.posted == [(SHA, "success", OVERRIDE_SUCCESS)]


def test_a_required_check_that_failed_on_the_second_page_removes_ready() -> None:
    """One failed check on page two: `ready` goes, and for the failure, not as 'not run'."""
    gh = PagedGitHub(
        [_filler(100), [GREEN[0], {**GREEN[1], "conclusion": "failure"}]],
        pull={"labels": [{"name": LABEL}]},
    )
    gh.review_list, gh.review_run_list = [], []
    assert guard(gh, _ready_event(), REQUIRED, "run") is False
    assert gh.removed == 1
    assert "`hygiene` concluded failure" in gh.comments[0]
    assert "has not run" not in gh.comments[0]
    assert all(state != "success" for _, state, _ in gh.posted)


def test_an_unreadable_second_page_keeps_the_gate_pending() -> None:
    """Page one is green and page two cannot be read: the list is not complete, so no success."""
    gh = PagedGitHub([_filler(98) + list(GREEN), []], unreadable_from=2, totals=[120])
    with suppress(urllib.error.URLError):  # the gate may raise instead of posting
        auto(gh, 7, REQUIRED, "run")
    assert all(state == "pending" for _, state, _ in gh.posted)
    assert not any(
        description == AUTO_SUCCESS for _, _, description in gh.posted
    )


def test_a_newer_failure_on_a_later_page_is_not_hidden_by_an_older_success() -> None:
    """The question in #968: an older success on page one must not cover a newer failure of
    the same name and workflow on page two."""
    older = {
        "name": "check",
        "id": 1,
        "status": "completed",
        "conclusion": "success",
        "started_at": "2026-12-30T01:00:00Z",
        "check_suite": {"id": 5},
    }
    newer = {**older, "id": 2, "conclusion": "failure", "started_at": "2026-12-30T02:00:00Z"}
    gh = PagedGitHub([_filler(98) + [older, GREEN[1]], [newer]])
    gh.workflow_run_list = [
        {"id": 9, "check_suite_id": 5, "path": ".github/workflows/pr.yml", "event": "pull_request"}
    ]
    auto(gh, 7, REQUIRED, "run")
    # The gate posts no success over the failure that is already there; the failure is the
    # gate's own reading of every page.
    assert all(state != "success" for _, state, _ in gh.posted)
    assert "`check` concluded failure" in tier1_problems(gh.check_runs(SHA), REQUIRED)


def test_an_unreadable_second_page_keeps_the_gate_pending_and_ready_in_place() -> None:
    """The Lab lead's decision for #968: a page that cannot be read is no reason to remove
    `ready`. The gate stays pending and the label stays until the list can be read again."""
    gh = PagedGitHub(
        [_filler(98) + list(GREEN), []], unreadable_from=2, totals=[120],
        pull={"labels": [{"name": LABEL}]},
    )
    gh.review_list, gh.review_run_list = [], []
    with suppress(urllib.error.URLError):  # the gate may raise instead of posting
        guard(gh, _ready_event(), REQUIRED, "run")
    assert gh.removed == 0
    assert not any(state == "success" for _, state, _ in gh.posted)


def test_a_failed_second_group_on_a_later_page_is_not_hidden_by_a_passed_first_group() -> None:
    """The reviewer's case on #968: a commit that heads both the pull request and `main` carries
    every required check twice, once per workflow. The passed group stays on page one and the
    failed group has sunk to page two. The gate must not post success."""
    passed = {
        "name": "check",
        "id": 1,
        "status": "completed",
        "conclusion": "success",
        "started_at": "2026-12-30T01:00:00Z",
        "check_suite": {"id": 5},
    }
    failed = {
        "name": "check",
        "id": 2,
        "status": "completed",
        "conclusion": "failure",
        "started_at": "2026-12-30T01:30:00Z",
        "check_suite": {"id": 6},
    }
    gh = PagedGitHub([_filler(98) + [passed, GREEN[1]], [failed]])
    gh.workflow_run_list = [
        {"id": 9, "check_suite_id": 5, "path": ".github/workflows/pr.yml", "event": "pull_request"},
        {"id": 10, "check_suite_id": 6, "path": ".github/workflows/ci.yml", "event": "push"},
    ]
    auto(gh, 7, REQUIRED, "run")
    # The gate posts no success over the failure that is already there; the failure is the
    # gate's own reading of every page.
    assert all(state != "success" for _, state, _ in gh.posted)
    assert "`check` concluded failure" in tier1_problems(gh.check_runs(SHA), REQUIRED)


# --- the advertised total (#968, pull request 974) -------------------------------------------------
#
# GitHub supplies ``total_count`` on every check-runs page. The gate uses it to notice a list
# that changed under it (a total that grows, shrinks or vanishes between pages), a short last
# page that is still below the total, and a count that is not a number. In each case nothing
# is posted as success and ``ready`` stays; with the right count, several green pages pass.


def _ready_on_green_first_page() -> PagedGitHub:
    """Page one holds every required check, green; the owner has added ``ready``."""
    gh = PagedGitHub(
        [_filler(98) + list(GREEN), _filler(100), _filler(20)],
        totals=[220, 220, 220],
        pull={"labels": [{"name": LABEL}]},
    )
    gh.review_list, gh.review_run_list = [], []
    return gh


def _nothing_green_and_ready_stays(gh: PagedGitHub) -> None:
    with suppress(urllib.error.URLError):  # the gate may raise instead of posting
        guard(gh, _ready_event(), REQUIRED, "run")
    assert gh.removed == 0
    assert not any(state == "success" for _, state, _ in gh.posted)
    with suppress(urllib.error.URLError):
        auto(gh, 7, REQUIRED, "run")
    assert not any(state == "success" for _, state, _ in gh.posted)


def test_a_total_that_changes_between_pages_keeps_the_gate_pending_and_ready_in_place() -> None:
    for totals in ([220, 240, 220], [220, 200, 200], [220, None, 220]):
        gh = _ready_on_green_first_page()
        gh.totals = totals
        _nothing_green_and_ready_stays(gh)
        assert 2 in gh.check_reads, totals  # the change was seen on a later page


def test_a_short_last_page_below_the_total_keeps_the_gate_pending_and_ready_in_place() -> None:
    gh = _ready_on_green_first_page()
    gh.totals = [240, 240, 240]  # 220 runs read, 240 advertised, last page short: incomplete
    _nothing_green_and_ready_stays(gh)


def test_a_count_that_is_not_a_number_keeps_the_gate_pending_and_ready_in_place() -> None:
    for bad in ("many", 12.0, True, [220]):
        gh = _ready_on_green_first_page()
        gh.totals = [220, bad, 220]
        _nothing_green_and_ready_stays(gh)


def test_the_right_total_over_several_green_pages_still_passes_the_gate() -> None:
    gh = PagedGitHub([_filler(100), _filler(100), list(GREEN)], totals=[202, 202, 202])
    assert _state(gh) == "success"
    assert gh.check_reads[:3] == [1, 2, 3]
    ready = PagedGitHub(
        [_filler(100), _filler(98) + list(GREEN)], totals=[200, 200, 200],
        pull={"labels": [{"name": LABEL}]},
    )
    ready.review_list, ready.review_run_list = [], []
    assert guard(ready, _ready_event(), REQUIRED, "run") is False
    assert ready.posted == [(SHA, "success", OVERRIDE_SUCCESS)] and ready.removed == 0


# --- #1019: after a base change every kind of green goes back to pending ------------------------------

EVERY_GREEN = [
    AUTO_SUCCESS,
    FORK_SUCCESS,
    BRANCH_SUCCESS,
    OVERRIDE_SUCCESS,
    BRANCH_OVERRIDE_SUCCESS,
]


def _green_id(description: str) -> str:
    return description.split(" (")[0].split(";")[0][:40]


@pytest.mark.parametrize("green", EVERY_GREEN, ids=_green_id)
def test_a_base_change_takes_every_kind_of_green_back_to_pending(green: str) -> None:
    """The other four kinds already go back; the maintainer's override must too, so that
    nothing stays green that was not tested against the new base."""
    gh = FakeGitHub()
    gh.gates[SHA] = green
    event = _event("edited", changes={"base": {"ref": {"from": "main"}}})
    assert guard(gh, event, REQUIRED, "run") is False
    assert gh.posted == [(SHA, "pending", "automatic route: " + BASE_CHANGED)]


@pytest.mark.parametrize("labeled", [False, True], ids=["label-gone", "label-kept"])
def test_the_sweep_judges_an_overridden_green_again_only_once_the_label_is_gone(
    labeled: bool,
) -> None:
    """A green by override whose base changed behind the gate: the sweep judges it again when
    the ready label is gone, and leaves it alone while the label is there."""
    gh = FakeGitHub()
    gh.gates[SHA] = OVERRIDE_SUCCESS
    if labeled:
        gh.pr["labels"] = [{"name": LABEL}]
    sweep(gh, REQUIRED, "run")
    if labeled:
        assert gh.posted == [], (
            "the sweep judged a pull request that still has the label"
        )
    else:
        assert gh.posted, "the sweep left the overridden green alone"
        assert gh.posted[-1][2] != OVERRIDE_SUCCESS or gh.posted[-1][1] != "success", (
            "the override stood"
        )


# --- #1020: an automatic base change counts like one by hand, and a page without a total is no verdict ---


def _ev(kind: str, created_at: str, label: str | None = None) -> dict[str, Any]:
    event: dict[str, Any] = {"event": kind, "created_at": created_at}
    if label is not None:
        event["label"] = {"name": label}
    return event


def test_an_automatic_base_change_after_ready_makes_the_label_stale() -> None:
    """F10: GitHub records an automatic retarget as ``automatic_base_ref_changed``. A ready
    label from before it approves nothing: the base was changed under the approval."""
    events = [
        _ev("labeled", "2026-10-20T04:00:00Z", LABEL),
        _ev("automatic_base_ref_changed", "2026-10-20T04:05:00Z"),
    ]
    assert ready_is_stale(events) is True


def test_a_fresh_ready_after_an_automatic_base_change_counts() -> None:
    events = [
        _ev("automatic_base_ref_changed", "2026-10-20T04:05:00Z"),
        _ev("labeled", "2026-10-20T04:06:00Z", LABEL),
    ]
    assert ready_is_stale(events) is False


def test_a_base_change_by_hand_makes_ready_stale_also_in_the_same_second() -> None:
    events = [
        _ev("labeled", "2026-10-20T04:05:00Z", LABEL),
        _ev("base_ref_changed", "2026-10-20T04:05:00Z"),
    ]
    assert ready_is_stale(events) is True
    assert ready_is_stale([events[1], _ev("labeled", "2026-10-20T04:05:01Z", LABEL)]) is False


class _EventsGitHub(FakeGitHub):
    """Answers the PR's events from a list and reads the base change the real way."""

    base_changed_at = GitHub.base_changed_at

    def __init__(self, events: list[dict[str, Any]], *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.events = events

    def pages(self, path: str, key: str | None = None, limit: int = 30) -> list[dict[str, Any]]:
        if "/events" in path:
            return self.events
        return super().pages(path, key=key, limit=limit)


def test_an_automatic_base_change_makes_earlier_evidence_stale() -> None:
    """The other place in the gate that knows only ``base_ref_changed``: tier 1 that ran
    before an automatic retarget judged another diff and must not count."""
    gh = _EventsGitHub([_ev("automatic_base_ref_changed", "2")])
    assert "before the PR's base changed" in _reason(gh)
    fresh = _EventsGitHub([_ev("automatic_base_ref_changed", "0")])
    assert _state(fresh) == "success"


def test_a_check_runs_page_without_total_count_is_refused_even_when_it_looks_complete() -> None:
    """F9: without ``total_count`` a short page cannot prove that nothing is missing."""
    gh = PagedGitHub([list(GREEN)], leave_out_total=True)
    with pytest.raises(urllib.error.URLError):
        gh.check_runs(SHA)


def test_a_failing_required_check_cannot_get_lost_behind_a_page_without_total_count() -> None:
    """Page one lists a passing check and carries no total; the failing required check sits on
    page two. The gate must not post any success on the first page's word, and ``ready`` stays
    until the list can be read."""
    failed = {**GREEN[0], "conclusion": "failure", "started_at": "2"}
    gh = PagedGitHub(
        [[GREEN[0], GREEN[1]], [failed]], leave_out_total=True,
        pull={"labels": [{"name": LABEL}]},
    )
    gh.review_list, gh.review_run_list = [], []
    _nothing_green_and_ready_stays(gh)


@pytest.mark.parametrize(
    "pages, totals",
    [
        ([list(GREEN)], [len(GREEN)]),
        ([_filler(100), list(GREEN)], [100 + len(GREEN), 100 + len(GREEN)]),
    ],
    ids=["one-page", "several-pages"],
)
def test_complete_results_with_a_correct_total_count_are_accepted(pages, totals) -> None:
    gh = PagedGitHub(pages, totals=totals)
    runs = gh.check_runs(SHA)
    assert sorted(r["name"] for r in runs if not r["name"].startswith("filler-")) == sorted(REQUIRED)


# --- two pull requests with the same head (#1027) ------------------------------------------------

EARLIER, LATER = "2026-10-20T03:00:00Z", "2026-10-20T04:10:00Z"


def _run_of(number: int, sha: str = SHA, **changes: Any) -> dict[str, Any]:
    """A finished review run of one pull request that left no review."""
    title = f"OpenCode review of #{number} at {sha}"
    return {**REVIEW_RUN, "id": number * 10, "display_title": title, **changes}


class SharedHead(FakeGitHub):
    """Pull requests #7, #9 and #97 with one head. Reviews and runs are read as from GitHub."""

    review_runs = GitHub.review_runs

    def __init__(self, *runs: dict[str, Any], open_: tuple[int, ...] = (9,)) -> None:
        super().__init__()
        self.pulls = {
            n: {**self.pr, "number": n, "state": "open" if n in open_ else "closed"}
            for n in (7, 9, 97)
        }
        self.review_run_list = list(runs)
        self.reviews_of: dict[int, list[dict[str, Any]]] = {}

    def call(self, method: str, path: str, body: Any = None) -> Any:
        if method == "GET" and f"/actions/workflows/{REVIEW_WORKFLOW}/runs?" in path:
            return {"workflow_runs": self.review_run_list}
        return super().call(method, path, body)

    def pull(self, number: int, wait: bool = True) -> dict[str, Any]:
        return self.pulls[number]

    def open_pulls(self) -> list[dict[str, Any]]:
        return [pull for pull in self.pulls.values() if pull["state"] == "open"]

    def open_pulls_with_head(self, sha: str) -> list[int]:
        return [pull["number"] for pull in self.open_pulls() if pull["head"]["sha"] == sha]

    def reviews(self, number: int) -> list[dict[str, Any]]:
        return self.reviews_of.get(number, [])

    def dispatch_review(self, number: int, sha: str, force: bool = False) -> None:
        super().dispatch_review(number, sha, force)
        self.review_run_list.insert(0, _run_of(number, sha, status="in_progress", conclusion=None))


def _reason_of(gh: SharedHead, number: int) -> str:
    auto(gh, number, REQUIRED, "run")
    return gh.posted[-1][2]


# What the run of the other pull request can look like.
FOREIGN = {
    "finished": {},
    "running": {"status": "in_progress", "conclusion": None},
    "failed": {"conclusion": "failure"},
    "cancelled": {"conclusion": "cancelled"},
    "repeats-used-up": {"run_attempt": ci_gate.REVIEW_RERUNS},
}


@pytest.mark.parametrize("order", [(7, 9), (9, 7)], ids=["7-first", "9-first"])
def test_two_prs_with_one_head_each_get_their_own_review(order: tuple[int, int]) -> None:
    """Asked directly: while both are open, the gate stops at the shared head before it asks."""
    gh = SharedHead(open_=order)
    for number in order:
        assert request_review(gh, gh.pulls[number], sweeping=True) == "review requested"
    assert gh.dispatched == [(number, SHA) for number in order]
    for number in order:  # Each one has its own now.
        assert request_review(gh, gh.pulls[number], sweeping=True) == "review running"
    assert len(gh.dispatched) == 2 and gh.reran == []


@pytest.mark.parametrize("wait", [True, False], ids=["event", "sweep"])
@pytest.mark.parametrize("other", [7, 97])
@pytest.mark.parametrize("foreign", FOREIGN)
def test_the_review_run_of_another_pr_with_this_head_does_not_count(
    foreign: str, other: int, wait: bool
) -> None:
    gh = SharedHead(_run_of(other, **FOREIGN[foreign]))
    auto(gh, 9, REQUIRED, "run", wait=wait)
    assert gh.dispatched == [(9, SHA)] and gh.forced == [False]
    assert gh.posted[-1][1:] == ("pending", f"{AUTO_PENDING}{NO_REVIEW}; review requested")
    assert gh.layer1[LIMITS][0] == "success"
    assert gh.reran == []


@pytest.mark.parametrize("newest", [7, 9])
def test_only_the_run_of_the_same_pr_is_repeated(newest: int) -> None:
    runs = [_run_of(n, run_started_at=LATER if n == newest else EARLIER) for n in (7, 9)]
    for number in (7, 9):
        gh = SharedHead(*runs, open_=(number,))
        auto(gh, number, REQUIRED, "run", wait=False)
        assert gh.reran == [f"/actions/runs/{number * 10}/rerun"]
        assert gh.dispatched == []


def test_the_repeats_of_two_prs_with_one_head_are_counted_apart() -> None:
    used_up = _run_of(9, run_attempt=ci_gate.REVIEW_RERUNS, run_started_at=EARLIER)
    runs = [_run_of(7, run_started_at=LATER), used_up]
    gh = SharedHead(*runs)
    auto(gh, 9, REQUIRED, "run", wait=False)
    assert gh.reran == [] and gh.dispatched == []
    assert gh.layer1[LIMITS][0] == "failure"
    gh = SharedHead(*runs, open_=(7,))
    auto(gh, 7, REQUIRED, "run", wait=False)
    assert gh.reran == ["/actions/runs/70/rerun"]
    assert gh.layer1[LIMITS][0] == "success"


def test_a_clean_review_counts_only_for_the_pr_that_its_run_names() -> None:
    """The run of #7 was going when the review of #9 was posted, but it cannot have posted it."""
    gh = SharedHead(_run_of(7))
    gh.review_job_of = {70: [dict(REVIEW_JOB)]}
    gh.reviews_of = {7: [dict(REVIEW)], 9: [dict(REVIEW)]}
    assert _reason_of(gh, 9) == f"{AUTO_PENDING}{UNATTRIBUTED}; review requested"
    assert gh.dispatched == [(9, SHA)] and gh.forced == [True]
    gh = SharedHead(_run_of(7), open_=(7,))
    gh.review_job_of = {70: [dict(REVIEW_JOB)]}
    gh.reviews_of = {7: [dict(REVIEW)], 9: [dict(REVIEW)]}
    assert _reason_of(gh, 7) == AUTO_SUCCESS
    assert gh.dispatched == []


@pytest.mark.parametrize("order", [(7, 9), (9, 7)], ids=["7-first", "9-first"])
def test_answers_remembered_in_one_pass_are_kept_apart_for_each_pr(order: tuple[int, int]) -> None:
    gh = SharedHead(_run_of(7, run_attempt=ci_gate.REVIEW_RERUNS), _run_of(9), open_=order)
    with ci_gate.judging(gh):
        limits = {n: ci_gate.layer1_verdicts(gh, gh.pulls[n], False)[LIMITS][0] for n in order}
    assert limits == {7: "failure", 9: "success"}


@pytest.mark.parametrize("wait", [True, False], ids=["event", "sweep"])
def test_a_pr_with_a_review_of_its_own_gets_no_second_run(wait: bool) -> None:
    gh = SharedHead()
    for _ in range(3):
        auto(gh, 9, REQUIRED, "run", wait=wait)
    assert gh.dispatched == [(9, SHA)] and gh.reran == []
    assert gh.posted[-1][2] == f"{AUTO_PENDING}{NO_REVIEW}; review running"
    gh = SharedHead(_run_of(9))
    gh.review_job_of = {90: [dict(REVIEW_JOB)]}
    gh.reviews_of = {9: [dict(REVIEW)]}
    auto(gh, 9, REQUIRED, "run", wait=wait)
    assert gh.posted[-1][2] == AUTO_SUCCESS
    assert gh.dispatched == [] and gh.reran == []


@pytest.mark.parametrize("foreign", FOREIGN)
def test_a_review_of_an_older_commit_of_the_same_pr_does_not_count(foreign: str) -> None:
    gh = SharedHead(_run_of(9, OLD, **FOREIGN[foreign]))
    gh.reviews_of = {9: [{**REVIEW, "body": CLEAN.replace(SHA, OLD)}]}
    assert _reason_of(gh, 9) == f"{AUTO_PENDING}{NO_REVIEW}; review requested"
    assert gh.dispatched == [(9, SHA)] and gh.reran == []


@pytest.mark.parametrize("order", [(7, 9), (9, 7)], ids=["7-first", "9-first"])
def test_two_open_prs_with_one_head_are_never_green(order: tuple[int, int]) -> None:
    """The gate is a status of the commit, so the green of one would be the green of both."""
    gh = SharedHead(_run_of(7), _run_of(9), open_=order)
    gh.review_job_of = {70: [dict(REVIEW_JOB)], 90: [dict(REVIEW_JOB)]}
    gh.reviews_of = {7: [dict(REVIEW)], 9: [dict(REVIEW)]}
    for number in order:
        assert "head is also the head of open PR" in _reason_of(gh, number)
    assert {state for _, state, _ in gh.posted} == {"pending"}


@pytest.mark.parametrize("runs", ["none", "running", "failed"])
@pytest.mark.parametrize("order", [(7, 9), (9, 7)], ids=["7-first", "9-first"])
def test_the_sweep_starts_and_repeats_nothing_for_two_open_prs_with_one_head(
    order: tuple[int, int], runs: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    earlier = [] if runs == "none" else [_run_of(n, **FOREIGN[runs]) for n in order]
    gh = SharedHead(*earlier, open_=order)
    gh.gates = {SHA: f"{AUTO_PENDING}{NO_REVIEW}"}
    slot = 0 if order == (7, 9) else 1  # The sweep starts one pull request further each slot.
    monkeypatch.setattr(time, "time", lambda: slot * SWEEP_SLOT_S + 5.0)
    sweep(gh, REQUIRED, "run")
    assert gh.dispatched == [] and gh.reran == []
    others = [f"head is also the head of open PR #{n}" for n in reversed(order)]
    assert gh.posted == [(SHA, "pending", f"{AUTO_PENDING}{other}") for other in others]
