"""Exercise the command entry point and the same REST paths used by the workflow."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Lock
from typing import Any
from urllib.parse import parse_qs

import pytest

from scripts.ci import claims
from scripts.ci.gate import GitHub


class Repo(GitHub):
    def __init__(self) -> None:
        super().__init__("OtherOwner/demo", "")
        self.assigned: list[str] = []
        self.labels = {"agent/human-only", "status/review-needed"}
        self.comments: list[str] = []
        self.drop = False
        self.open = True
        self.count = 0
        self.calls: list[tuple[str, str]] = []

    def call(self, method: str, path: str, body: Any = None) -> Any:
        self.calls.append((method, path))
        if method == "GET" and path == "/issues/7":
            return {
                "state": "open" if self.open else "closed",
                "labels": [{"name": name} for name in self.labels],
                "assignees": [{"login": login} for login in self.assigned],
                "user": {"type": "Bot"},
            }
        if method == "GET" and path.startswith("/issues?"):
            params = parse_qs(path.split("?")[1])
            assert params["state"] == ["open"]
            assert params["labels"] == ["status/claimed"]
            assert len(params["assignee"]) == 1
            return [{}] * self.count + [{"pull_request": {}}]
        if path == "/issues/7/assignees":
            if method == "POST":
                if not self.drop:
                    self.assigned.extend(body["assignees"])
            else:
                assert method == "DELETE"
                for user in body["assignees"]:
                    self.assigned.remove(user)
        elif method == "POST" and path == "/issues/7/labels":
            self.labels.update(body["labels"])
        elif method == "DELETE" and path == "/issues/7/labels/status%2Fclaimed":
            self.labels.remove("status/claimed")
        elif method == "POST" and path == "/issues/7/comments":
            self.comments.append(body["body"])
        else:
            raise AssertionError((method, path))


@pytest.fixture
def repo(monkeypatch: pytest.MonkeyPatch) -> Repo:
    gh = Repo()
    monkeypatch.setattr(claims, "GitHub", lambda *_: gh)
    for key, value in {
        "GITHUB_TOKEN": "",
        "GITHUB_REPOSITORY": gh.repo,
        "ISSUE": "7",
        "ACTION": "created",
        "IS_PR": "false",
        "COMMENTER": "alice",
        "USER_TYPE": "User",
        "COMMENT_BODY": " \n/claim\t ",
    }.items():
        monkeypatch.setenv(key, value)
    return gh


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("ACTION", "edited"),
        ("IS_PR", "true"),
        ("USER_TYPE", "Bot"),
        ("COMMENTER", "tool[bot]"),
        ("COMMENT_BODY", "/claim please"),
        ("COMMENT_BODY", "prefix\n/claim"),
        ("COMMENT_BODY", "/claim\n/unclaim"),
        ("COMMENT_BODY", "$(echo /claim)"),
        ("COMMENT_BODY", "/Unclaim"),
        ("COMMENT_BODY", ""),
    ],
)
def test_ignored(
    repo: Repo, monkeypatch: pytest.MonkeyPatch, key: str, value: str
) -> None:
    monkeypatch.setenv(key, value)
    claims.main()
    assert repo.calls == []


def test_claim_bot_issue_with_human_review_labels(repo: Repo) -> None:
    repo.count = 2
    claims.main()
    assert repo.assigned == ["alice"]
    assert repo.labels == {"agent/human-only", "status/review-needed", "status/claimed"}
    assert len(repo.comments) == 1 and "/unclaim" in repo.comments[0]
    assert repo.calls[-4:-1] == [
        ("POST", "/issues/7/assignees"),
        ("POST", "/issues/7/labels"),
        ("GET", "/issues/7"),
    ]


@pytest.mark.parametrize(
    "reason",
    [
        "closed",
        "status/blocked",
        "status/triage",
        "status/needs-info",
        "assigned",
        "limit",
    ],
)
def test_refusal(repo: Repo, reason: str) -> None:
    expected = reason
    if reason == "closed":
        repo.open = False
        expected = "reopens"
    elif reason == "assigned":
        repo.assigned = ["bob"]
        expected = "@bob"
    elif reason == "limit":
        repo.count = 3
        expected = "/unclaim"
    else:
        repo.labels.add(reason)
    claims.main()
    assert len(repo.comments) == 1 and expected in repo.comments[0]
    assert [path for method, path in repo.calls if method != "GET"] == [
        "/issues/7/comments"
    ]


def test_limit_exempts_repository_owner(
    repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo.count = 10
    monkeypatch.setenv("COMMENTER", "otherowner")
    claims.main()
    assert repo.assigned == ["otherowner"]


def test_dropped_assignment(repo: Repo) -> None:
    repo.drop = True
    claims.main()
    assert not repo.assigned and "status/claimed" not in repo.labels
    assert len(repo.comments) == 1 and "did not assign" in repo.comments[0]


@pytest.mark.parametrize("actor", ["alice", "OtherOwner", "bob"])
def test_unclaim(repo: Repo, monkeypatch: pytest.MonkeyPatch, actor: str) -> None:
    repo.assigned = ["alice"]
    repo.labels.add("status/claimed")
    monkeypatch.setenv("COMMENTER", actor)
    monkeypatch.setenv("COMMENT_BODY", " /unclaim ")
    claims.main()
    assert repo.assigned == (["alice"] if actor == "bob" else [])
    assert ("status/claimed" in repo.labels) == (actor == "bob")
    assert len(repo.comments) == 1


def test_simultaneous_claims(repo: Repo) -> None:
    # Model the workflow's per-issue admission before reading current state.
    workflow = (
        Path(__file__).resolve().parents[3] / ".github/workflows/claims.yml"
    ).read_text()
    assert (
        "group: claim-issue-${{ github.event.issue.number }}\n      cancel-in-progress: false"
        in workflow
    )
    assert "group: claim-user-${{ github.event.comment.user.id }}" in workflow
    start = Barrier(2)
    issue = Lock()

    def run(login: str) -> str | None:
        start.wait(timeout=5)
        with issue:
            return claims.handle(repo, 7, login, "/claim")

    with ThreadPoolExecutor(max_workers=2) as pool:
        replies = list(pool.map(run, ["alice", "bob"]))
    assert len(repo.assigned) == 1
    assert sum("Wait for release" in str(reply) for reply in replies) == 1
    assert all(f"@{repo.assigned[0]}" in str(reply) for reply in replies)


def test_workflow_uses_only_trusted_scripts_and_data_inputs() -> None:
    workflow = (
        Path(__file__).resolve().parents[3] / ".github/workflows/claims.yml"
    ).read_text()
    assert "issue_comment:\n    types: [created]" in workflow
    assert "permissions:\n  contents: read\n  issues: write\n\n" in workflow
    assert "REF: ${{ github.workflow_sha }}" in workflow
    assert "COMMENTER: ${{ github.event.comment.user.login }}" in workflow
    assert "COMMENT_BODY: ${{ github.event.comment.body }}" in workflow
    assert "secrets." not in workflow
    assert "checkout" not in workflow
    for step in workflow.split("run: ")[1:]:
        assert "${{" not in step.split("\n      - name:")[0]
