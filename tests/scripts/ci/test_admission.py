from copy import deepcopy
from datetime import UTC, datetime
from unittest.mock import Mock

import pytest

from scripts.ci import admission as ci
from scripts.ci import fork_review

HEAD = "a" * 40
BASE = "b" * 40


@pytest.fixture
def fork():
    gh = Mock(repo="example/repo")
    pr = {
        "number": 7,
        "title": "Fix the example",
        "created_at": "2025-12-31",
        "user": {"id": 12},
        "head": {
            "repo": {"id": 1, "fork": True, "owner": {"login": "dev"}},
            "ref": "topic",
            "sha": HEAD,
        },
        "base": {"ref": "main", "sha": BASE},
        "state": "open",
        "mergeable": True,
        "changed_files": 1,
        "merge_commit_sha": "merge",
        "labels": [{"name": ci.LABEL}],
    }
    event = {
        "action": "labeled",
        "pull_request": pr,
        "sender": {"id": 42},
        "label": pr["labels"][0],
    }
    grant = {
        "event": "labeled",
        "label": event["label"],
        "id": 123,
        "actor": {"login": "owner", "id": 42},
        "created_at": datetime.now(UTC).isoformat(),
    }
    run = {
        "head_repository": {"id": 1},
        "head_branch": "topic",
        "head_sha": HEAD,
        "workflow_id": 9,
        "path": ".github/workflows/pr.yml",
        "event": "pull_request",
        "display_title": f"CI #7 at {BASE}",
        "created_at": "2026-01-01",
        "id": 15,
        "run_attempt": 1,
        "conclusion": "action_required",
    }
    gh.pull.return_value = pr
    gh.file_entries.return_value = [
        {"filename": "client/example.py", "changes": 10, "status": "modified"}
    ]
    gh.role.return_value = "maintain"
    gh.history = {
        "/issues/7/events": [grant],
        "/pulls?state=all&head=dev%3Atopic": [pr],
        "/issues/7/comments": [],
        f"/commits/{HEAD}/statuses": [],
    }
    gh.pages.side_effect = gh.history.__getitem__
    gh.approved = []
    gh.merge = {"parents": [{"sha": BASE}, {"sha": HEAD}], "tree": {"sha": "tree"}}

    def api(method, path, body=None):
        if method == "GET":
            if path.startswith("/compare/"):
                return {"files": gh.file_entries.return_value}
            if path == "/git/ref/heads/main":
                return {"object": {"sha": BASE}}
            if path == ci.WORKFLOW:
                return {"id": 9}
            if path.startswith(ci.WORKFLOW + "/runs?"):
                return {"workflow_runs": [run]}
            if path.startswith("/git/trees/"):
                return {
                    "truncated": False,
                    "tree": [{"path": ".github", "sha": "same"}],
                }
            if path == "/git/commits/merge":
                return gh.merge
        elif path == f"/statuses/{HEAD}":
            gh.history[f"/commits/{HEAD}/statuses"].append(
                dict(body, creator={"login": ci.BOT})
            )
        elif path == "/issues/7/comments":
            gh.history[path].append(dict(body, id=4, user={"login": ci.BOT}))
        elif path == "/issues/comments/4":
            gh.history["/issues/7/comments"][0].update(body)
        elif path.endswith("/approve"):
            gh.approved.append(path)
        else:
            raise AssertionError(path)

    gh.call.side_effect = api
    return gh, event, run, grant


def test_accept_then_push_then_expand_then_revoke(fork):
    gh, event, run, grant = fork
    ci.process(gh, event)
    assert gh.approved == ["/actions/runs/15/approve"]
    event["action"] = "synchronize"
    run.update(id=16, head_sha="c" * 40)
    gh.merge["parents"][1]["sha"] = event["pull_request"]["head"]["sha"] = run[
        "head_sha"
    ]
    ci.process(gh, event)
    assert gh.approved[-1] == "/actions/runs/16/approve"
    assert len(gh.history["/issues/7/comments"]) == 1
    file = gh.file_entries.return_value[0]
    file["filename"] = "client/different.py"
    ci.process(gh, event)
    file["filename"] = "client/example.py"
    grant["id"] += 1
    ci.process(gh, event)
    assert len(gh.approved) == 2


@pytest.mark.parametrize(
    "case",
    [
        "hold",
        "removed",
        "write",
        "retarget",
        "expired",
        "stale",
        "protected",
        "rename",
        "auth",
        "incomplete",
        "merge",
        "budget",
    ],
)
def test_no_approval(fork, case):
    gh, event, run, grant = fork
    pr = event["pull_request"]
    file = gh.file_entries.return_value[0]
    if case == "hold":
        pr["labels"].append({"name": "pr/hold"})
    if case == "removed":
        pr["labels"].clear()
    if case == "write":
        gh.role.return_value = "write"
    if case == "retarget":
        gh.history["/issues/7/events"].append(
            {"event": "base_ref_changed", "created_at": grant["created_at"]}
        )
    if case == "expired":
        grant["created_at"] = "2020-01-01T00:00:00Z"
    if case == "stale":
        latest = deepcopy(pr)
        latest["head"]["sha"] = "d" * 40
        gh.pull.side_effect = [pr, latest]
    if case == "protected":
        file["filename"] = ".github/workflows/pr.yml"
    if case == "rename":
        file.update(previous_filename="scripts/ci/gate.py", status="renamed")
    if case == "auth":
        file["filename"] = "server/auth.py"
    if case == "incomplete":
        pr["changed_files"] = 2
    if case == "merge":
        gh.merge["parents"].reverse()
    if case == "budget":
        run.update(created_at=grant["created_at"], run_attempt=8)
    ci.process(gh, event)
    assert not gh.approved


@pytest.mark.parametrize(
    "change",
    [
        {"head_repository": {"id": 2}},
        {"workflow_id": 1},
        {"display_title": "CI #7 at stale"},
        {"event": "push"},
        {"head_sha": "stale"},
        {"head_branch": "other"},
    ],
)
def test_unrelated_run(fork, change):
    _, event, run, grant = fork
    assert ci.select_run(event["pull_request"], [dict(run, **change)], grant, 9) is None


@pytest.mark.parametrize(
    "case", ["green", "failed", "missing", "stale", "invalid", "hold", "empty"]
)
def test_review_after_admission(fork, monkeypatch, case):
    gh, event, run, _grant = fork
    pr = event["pull_request"]
    pr["draft"] = False
    gh.file_entries.return_value[0].update(changes=1, patch="+example()")
    ci.process(gh, event)
    run["conclusion"] = "failure" if case == "failed" else "success"
    gh.history["/actions/runs/15/jobs"] = [
        {"name": name, "conclusion": "success"}
        for name in ci.load_policy()["required_checks"]
    ]
    gh.pages.side_effect = lambda path, **kwargs: gh.history[path]
    if case == "missing":
        gh.history["/actions/runs/15/jobs"].pop()
    if case == "hold":
        pr["labels"].append({"name": "pr/hold"})

    def worker(*args):
        if case == "stale":
            pr["head"]["sha"] = "d" * 40
        if case == "empty":
            return "  "
        if case == "invalid":
            return '{"findings": [], "merge":true}'
        return '{"findings":[{"file":"client/example.py","severity":"P1","reason":"@owner check this"}]}'

    ask = Mock(side_effect=worker)
    monkeypatch.setattr(fork_review.model_worker, "ask_for_text", ask)
    if case in ("stale", "hold", "missing"):
        with pytest.raises(ci.Pause):
            fork_review.review(gh, run)
    else:
        fork_review.review(gh, run)
    comments = gh.history["/issues/7/comments"]
    if case in ("green", "invalid", "empty"):
        assert len(comments) == 2
        body = comments[-1]["body"]
        assert (
            "P1 client/example.py" if case == "green" else "review manually"
        ) in body
        assert "@owner" not in body
        if case == "empty":
            assert "returned no text" in body
            assert "No actionable" not in body
        with pytest.raises(ci.Pause):
            fork_review.review(gh, run)
        assert ask.call_count == 1
    else:
        assert len(comments) == 1
        assert ask.call_count == (case == "stale")


def test_partial_patch_cannot_receive_clean_review():
    with pytest.raises(ci.Pause):
        fork_review.messages([{"filename": "file", "patch": "+x", "changes": 2}])


@pytest.mark.parametrize("case", ["pass", "old", "wrong", "partial", "failed"])
def test_final_current_native_evidence(fork, case):
    from scripts.ci.gate import admitted_ci_problem

    gh, event, run, _ = fork
    pr = event["pull_request"]
    run["conclusion"] = "failure" if case == "failed" else "success"
    if case == "wrong":
        run["display_title"] = "CI #8 at " + BASE
    gh.pages.side_effect = None
    gh.pages.return_value = (
        [] if case == "partial" else [{"name": "required", "conclusion": "success"}]
    )
    if case == "old":
        gh.call.side_effect = [
            {"id": 9},
            {"workflow_runs": [run]},
            {"object": {"sha": "stale"}},
        ]
    assert (admitted_ci_problem(gh, pr, ["required"]) is None) == (case == "pass")


def test_sensitive_scope_gets_feedback_but_never_auto_approval(fork, monkeypatch):
    gh, event, run, _ = fork
    event["pull_request"]["draft"] = False
    gh.file_entries.return_value[0].update(
        filename="server/account_cli.py", changes=1, patch="+new_prompt"
    )
    ci.process(gh, event)
    assert not gh.approved
    assert "manual" in gh.history["/issues/7/comments"][0]["body"]
    assert gh.history[f"/commits/{HEAD}/statuses"]
    run["conclusion"] = "success"
    gh.history["/actions/runs/15/jobs"] = [
        {"name": name, "conclusion": "success"}
        for name in ci.load_policy()["required_checks"]
    ]
    gh.pages.side_effect = lambda path, **kwargs: gh.history[path]
    monkeypatch.setattr(
        fork_review.model_worker, "ask_for_text", lambda *a: '{"findings":[]}'
    )
    fork_review.review(gh, run)
    assert "No actionable" in gh.history["/issues/7/comments"][-1]["body"]
    assert not gh.approved


def test_fork_feedback_jobs_can_comment_on_pull_requests():
    from pathlib import Path

    root = Path(__file__).resolve().parents[3] / ".github/workflows"
    for workflow, job in (("gate.yml", "admission"), ("gate-queue.yml", "fork-review")):
        section = (
            (root / workflow)
            .read_text()
            .split(f"\n  {job}:\n")[1]
            .split("    steps:")[0]
        )
        assert "pull-requests: write" in section


@pytest.mark.parametrize(
    "case", ["pending", "other_pr", "retarget", "previous", "workflow", "review"]
)
def test_pending_native_run_before_github_resolves_run_name(fork, case, monkeypatch):
    gh, event, run, grant = fork
    pr = event["pull_request"]
    run.update(display_title=pr["title"], pull_requests=[])
    monkeypatch.setattr(ci.time, "sleep", lambda _: None)
    if case == "other_pr":
        gh.history["/pulls?state=all&head=dev%3Atopic"].append({"number": 8})
    if case == "retarget":
        gh.history["/issues/7/events"].append(
            {"event": "base_ref_changed", "created_at": "2024"}
        )
    if case == "previous":
        run["created_at"] = "2024"
    if case == "workflow":
        monkeypatch.setattr(
            ci, "github_tree", lambda _, sha: "changed" if sha == HEAD else "same"
        )
    if case == "review":
        run["conclusion"] = "success"
        assert ci.select_run(pr, [run], grant, 9) is None
        return
    ci.process(gh, event)
    assert gh.approved == (["/actions/runs/15/approve"] if case == "pending" else [])


@pytest.mark.parametrize(
    "first", ["action_required", "failure", "cancelled", "wrong-head"]
)
def test_first_execution_after_workflow_approval(fork, first):
    gh, event, run, _ = fork
    event["pull_request"]["draft"] = False
    ci.process(gh, event)
    previous = dict(run, conclusion=first)
    if first == "wrong-head":
        previous.update(head_sha="stale", conclusion="action_required")
    original = gh.call.side_effect
    gh.call.side_effect = lambda method, path, body=None: (
        previous
        if path == "/actions/runs/15/attempts/1"
        else original(method, path, body)
    )
    run.update(run_attempt=2, conclusion="success")
    if first == "action_required":
        assert fork_review.eligible(gh, 7, run)[0].startswith(fork_review.MARK)
    else:
        with pytest.raises(ci.Pause):
            fork_review.eligible(gh, 7, run)


def test_approval_wait_does_not_double_charge_the_ci_budget(fork):
    _, event, run, grant = fork
    history = [
        dict(run, id=i, created_at=grant["created_at"], run_attempt=2) for i in range(7)
    ]
    assert ci.select_run(event["pull_request"], history, grant, 9)["id"] == 6
    with pytest.raises(ci.Pause, match="budget"):
        ci.select_run(
            event["pull_request"], history + [dict(history[-1], id=7)], grant, 9
        )


def test_routine_fork_two_heads_hold_review_and_final_gate(fork, monkeypatch):
    """Replay GitHub's two-stage approval format across a contributor fix."""
    worker = Mock(
        side_effect=[
            {
                "answer": '{"findings":[{"file":"client/example.py","severity":"P1","reason":"division by zero"}]}'
            },
            {"answer": '{"findings":[]}'},
        ]
    )
    _exercise_routine_fork(fork, monkeypatch, worker)


def _exercise_routine_fork(fork, monkeypatch, worker):
    from scripts.ci import gate, merge

    gh, event, run, _ = fork
    pr = event["pull_request"]
    pr.update(draft=False, author_association="FIRST_TIME_CONTRIBUTOR")
    files = gh.file_entries.return_value
    files[0].update(changes=2, patch="@@ -1 +1 @@\n-return 1\n+return 1 / 0")
    required = ci.load_policy()["required_checks"]
    jobs = [
        {"name": name, "status": "completed", "conclusion": "success"}
        for name in required
    ]
    gh.check_runs.return_value = jobs
    gh.labeled_by.return_value = "owner"
    original = gh.call.side_effect
    attempts = {}

    def api(method, path, body=None):
        if path in attempts:
            return attempts[path]
        if path == "/pulls/7":
            return pr
        if "/status?" in path:
            return {"statuses": gh.history.get(path.split("?")[0] + "es", [])}
        return original(method, path, body)

    gh.call.side_effect = api
    gh.pages.side_effect = lambda path, **kwargs: gh.history[path]
    monkeypatch.setattr(fork_review.model_worker, "result", worker)
    for i, sha in enumerate((HEAD, "c" * 40)):
        if i:
            event["action"] = "synchronize"
            pr["head"]["sha"] = gh.merge["parents"][1]["sha"] = sha
            files[0]["patch"] = "@@ -1 +1 @@\n-return 1\n+return 2"
        run.update(
            id=15 + i,
            head_sha=sha,
            display_title=pr["title"],
            run_attempt=1,
            conclusion="action_required",
            pull_requests=[],
        )
        if i:
            pr["labels"].append({"name": "pr/hold"})
            ci.process(gh, event)
            assert len(gh.approved) == 1
            pr["labels"].pop()
            event.update(action="unlabeled", label={"name": "pr/hold"})
        ci.process(gh, event)
        assert gh.approved == [f"/actions/runs/{15 + j}/approve" for j in range(i + 1)]
        attempts[f"/actions/runs/{run['id']}/attempts/1"] = deepcopy(run)
        run.update(
            display_title=f"CI #7 at {BASE}", run_attempt=2, conclusion="success"
        )
        gh.history[f"/actions/runs/{run['id']}/jobs"] = jobs
        fork_review.review(gh, run)
        comment = gh.history["/issues/7/comments"][-1]["body"]
        assert sha in comment
        assert ("No actionable" if i else "P1 client/example.py") in comment
        assert merge.still_mergeable(gh, 7, sha, required=required) is not None
    assert worker.call_count == 2
    pr["labels"].append({"name": "ready"})
    gh.open_pulls_with_head.return_value = [7]
    gh.gate_description.return_value = ""
    gh.memo = None

    def post_status(revision, state, description, url=None, context="merge-gate"):
        gh.history.setdefault(f"/commits/{revision}/statuses", []).insert(
            0,
            {
                "creator": {"login": ci.BOT},
                "context": context,
                "state": state,
                "description": description,
            },
        )

    gh.status.side_effect = post_status
    assert gate.override(gh, pr, required, "run") == []
    assert merge.still_mergeable(gh, 7, sha, required=required) is None
    assert merge.still_mergeable(gh, 7, HEAD, required=required) == "pushed since"


@pytest.mark.parametrize("path", ["CONTRIBUTING.md", "CONTRIBUTING.zh-CN.md"])
def test_root_contributor_guides_can_iterate_in_fork_ci(fork, path):
    gh, event, _, _ = fork
    gh.file_entries.return_value[0]["filename"] = path
    ci.process(gh, event)
    assert gh.approved == ["/actions/runs/15/approve"]


@pytest.mark.parametrize(
    "path", ["CONTRIBUTING.py", "SECURITY.md", "other.md", "AGENTS.md"]
)
def test_other_root_changes_still_require_manual_review(fork, path):
    gh, event, _, _ = fork
    gh.file_entries.return_value[0]["filename"] = path
    ci.process(gh, event)
    assert not gh.approved
