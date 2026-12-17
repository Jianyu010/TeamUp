from copy import deepcopy
from datetime import UTC, datetime
from unittest.mock import Mock

import pytest

from scripts.ci import admission as ci

HEAD = "a" * 40
BASE = "b" * 40


@pytest.fixture
def fork():
    gh = Mock(repo="example/repo")
    pr = {
        "number": 7,
        "user": {"id": 12},
        "head": {"repo": {"id": 1, "fork": True}, "ref": "topic", "sha": HEAD},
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
