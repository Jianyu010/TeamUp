"""The reminder issue for a release missing from the tests' list (docs/ci/README.md, "Release list").

While a published release is newer than the last one in ``RELEASES`` of ``tests/_old_release.py``,
the release script keeps one issue open that names it. The issue blocks no merge, the script closes
it when the list has caught up, it touches nothing else, and a problem with the check prints a
warning and never fails the release. GitHub is faked here: nothing reaches the network.
"""

from __future__ import annotations

import ast
import base64
import json
import re
import urllib.error
from pathlib import Path
from typing import Any

import pytest

from scripts.ci import release
from tests.scripts.ci.test_release import FakeGitHub

BOT = "github-actions[bot]"  # who the release job is on GitHub
LIST_PATH = "tests/_old_release.py"  # the list the reminder reads
REAL_LIST = Path(__file__).resolve().parents[3] / LIST_PATH

SHA_5_1 = "3f2a1c9d4e5b6a7f8c9d0e1f2a3b4c5d6e7f8091"
SHA_5_2 = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"
SHA_5_3 = "c83263102c4e762f347d92f71f12258687f79c30"
SHA_NEW = "9f8e7d6c5b4a39281706f5e4d3c2b1a098765432"
HEAD = "0d1e2f3a4b5c6d7e8f90a1b2c3d4e5f60718293a4"

# The newest listed release is v0.5.3; v0.6.0 is published and missing from the list.
LIST_ONE = f'"""The real code of an older release."""\n\nRELEASES = {{"v0.5.3": "{SHA_5_3}"}}\n'
# A list that is behind any release the fake has, so a check would find one missing.
LIST_BEHIND = f'RELEASES = {{"v0.0.1": "{SHA_5_1}"}}\n'


def issue(
    number: int,
    title: str,
    author: str = BOT,
    labels: tuple[str, ...] = (),
    pull_request: bool = False,
) -> dict[str, Any]:
    """One entry of GitHub's issue listing (a pull request comes with a ``pull_request`` key)."""
    found: dict[str, Any] = {
        "number": number,
        "title": title,
        "state": "open",
        "user": {"login": author},
        "labels": [{"name": name} for name in labels],
        "body": "…",
    }
    if pull_request:
        found["pull_request"] = {
            "url": f"https://api.github.com/repos/o/TeamUp/pulls/{number}"
        }
    return found


class ReminderGitHub(FakeGitHub):
    """The release fake plus what the reminder reads: the list, the tags, the issues.

    The issue listing answers with every issue in the asked state, whatever author is asked for:
    telling its own issue from other people's is the reminder's own job (issue #903), so a version
    that goes by the title alone is caught here.
    """

    def __init__(
        self,
        list_text: str,
        tags: dict[str, str] | None = None,
        issues: list[dict[str, Any]] | None = None,
    ) -> None:
        super().__init__(tags)
        self.list_text = list_text
        self.issues = list(issues or [])
        self.reads: list[str] = []
        self.list_failure: BaseException | None = None

    def _issues(self, path: str) -> list[dict[str, Any]]:
        query = dict(
            item.split("=", 1) for item in path.partition("?")[2].split("&") if "=" in item
        )
        state = query.get("state", "open")
        return [
            found
            for found in self.issues
            if state == "all" or found.get("state", "open") == state
        ]

    def pages(
        self, path: str, key: str | None = None, limit: int = 30
    ) -> list[dict[str, Any]]:
        base = path.split("?")[0]
        if base in ("/tags", "/issues"):
            self.reads.append(path)
        if base == "/issues":
            return self._issues(path)
        if base == "/tags":
            return [{"name": name, "commit": {"sha": sha}} for name, sha in self.tags.items()]
        return super().pages(path, key=key, limit=limit)

    def call(self, method: str, path: str, body: Any = None) -> Any:
        base = path.split("?")[0]
        if method == "GET" and base.startswith("/contents/"):
            self.reads.append(path)
            if self.list_failure is not None:
                raise self.list_failure
            return {
                "path": base[len("/contents/") :],
                "encoding": "base64",
                "content": base64.b64encode(self.list_text.encode()).decode(),
            }
        if method == "GET" and base == "/issues":
            self.reads.append(path)
            return self._issues(path)
        if method == "GET" and base == "/tags":
            self.reads.append(path)
            return [{"name": name, "commit": {"sha": sha}} for name, sha in self.tags.items()]
        return super().call(method, path, body)


def writes(gh: ReminderGitHub, method: str, path: str) -> list[tuple[str, str, Any]]:
    """The writes of ``method`` to ``path`` the fake recorded (a query string does not matter)."""
    return [
        write
        for write in gh.writes
        if write[0] == method and write[1].split("?")[0] == path
    ]


def label_names(body: dict[str, Any]) -> list[str]:
    return [
        str(label.get("name") if isinstance(label, dict) else label)
        for label in body.get("labels") or []
    ]


def run_main(
    monkeypatch: pytest.MonkeyPatch, gh: ReminderGitHub, argv: list[str]
) -> int:
    """``release.main`` against the fake: the real client is never built."""
    monkeypatch.setenv("GITHUB_REPOSITORY", gh.repo)
    monkeypatch.setenv("GITHUB_TOKEN", "fake-token")
    monkeypatch.setattr(release, "GitHub", lambda repo, token: gh)
    return release.main(argv)


def test_a_release_newer_than_the_list_opens_one_issue_that_names_it() -> None:
    gh = ReminderGitHub(LIST_ONE, tags={"v0.5.3": SHA_5_3, "v0.6.0": SHA_NEW})

    release.remind(gh, HEAD)

    created = writes(gh, "POST", "/issues")
    assert len(created) == 1 and gh.writes == created  # one issue, nothing else written
    body = created[0][2]
    assert body["title"] == release.REMINDER
    assert "v0.6.0" in body["body"]  # the version …
    assert SHA_NEW in body["body"]  # … and the full commit ID
    # Nothing is broken while the issue is open (Lab lead, issue #903).
    assert "priority/medium" in label_names(body)
    assert "priority/high" not in label_names(body)


@pytest.mark.parametrize(
    "labels",
    [(), ("type/test", "source/ci", "priority/high")],
    ids=["labels-removed", "priority-changed"],
)
def test_the_open_issue_is_updated_and_no_second_one_is_opened(
    labels: tuple[str, ...],
) -> None:
    """The issue is found by its author, so a changed label cannot lead to a second issue."""
    gh = ReminderGitHub(
        LIST_ONE,
        tags={"v0.5.3": SHA_5_3, "v0.6.0": SHA_NEW},
        issues=[issue(903, release.REMINDER, labels=labels)],
    )

    release.remind(gh, HEAD)

    assert writes(gh, "POST", "/issues") == []  # no second issue
    updates = writes(gh, "PATCH", "/issues/903")
    assert len(updates) == 1 and gh.writes == updates  # the open one, and nothing else
    assert "v0.6.0" in updates[0][2]["body"] and SHA_NEW in updates[0][2]["body"]
    assert [w for w in gh.writes if (w[2] or {}).get("state") == "closed"] == []


def test_the_issue_is_closed_once_the_list_has_the_last_release() -> None:
    gh = ReminderGitHub(
        LIST_ONE, tags={"v0.5.3": SHA_5_3}, issues=[issue(903, release.REMINDER)]
    )

    release.remind(gh, HEAD)

    assert [w[1].split("?")[0] for w in gh.writes] == ["/issues/903"]  # only that issue
    assert gh.writes[0][0] == "PATCH"
    assert gh.writes[0][2].get("state") == "closed"


def test_nothing_is_written_when_the_list_has_the_last_release_and_no_issue_is_open() -> None:
    gh = ReminderGitHub(LIST_ONE, tags={"v0.5.3": SHA_5_3})

    release.remind(gh, HEAD)

    assert gh.writes == []


def test_releases_older_than_the_newest_listed_one_are_not_named() -> None:
    gh = ReminderGitHub(
        LIST_ONE,
        tags={
            "v0.5.1": SHA_5_1,
            "v0.5.2": SHA_5_2,
            "v0.5.3": SHA_5_3,
            "v0.6.0": SHA_NEW,
        },
    )

    release.remind(gh, HEAD)

    created = writes(gh, "POST", "/issues")
    assert len(created) == 1
    text = created[0][2]["body"]
    assert "v0.6.0" in text and SHA_NEW in text  # the one newer than the list
    for name, sha in (("v0.5.1", SHA_5_1), ("v0.5.2", SHA_5_2)):
        assert name not in text and sha not in text


@pytest.mark.parametrize(
    "newer", [True, False], ids=["a-release-is-missing", "the-list-has-caught-up"]
)
def test_an_issue_of_somebody_else_another_title_or_a_pull_request_is_left_alone(
    newer: bool,
) -> None:
    others = [
        issue(1, release.REMINDER, author="someone-else"),
        issue(2, f"{release.REMINDER} (nightly)"),  # the bot's, but not exactly its title
        issue(3, "Nightly failed on main"),
        issue(4, release.REMINDER, pull_request=True),  # a pull request shows up here too
    ]
    tags = {"v0.5.3": SHA_5_3} | ({"v0.6.0": SHA_NEW} if newer else {})
    gh = ReminderGitHub(LIST_ONE, tags=tags, issues=others)

    release.remind(gh, HEAD)

    touched = {w[1].split("?")[0] for w in gh.writes}
    assert touched.isdisjoint({"/issues/1", "/issues/2", "/issues/3", "/issues/4"})
    if newer:  # it still does its own work
        created = writes(gh, "POST", "/issues")
        assert len(created) == 1 and created[0][2]["title"] == release.REMINDER
    else:
        assert gh.writes == []


@pytest.mark.parametrize(
    "failure",
    [
        RuntimeError("no answer"),
        KeyError("content"),
        urllib.error.URLError("no route to host"),
    ],
    ids=["runtime", "key", "url"],
)
def test_a_problem_with_the_check_warns_and_never_fails_the_release(
    failure: BaseException,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gh = ReminderGitHub(LIST_ONE)
    gh.list_failure = failure
    out = tmp_path / "release.json"

    code = run_main(
        monkeypatch, gh, ["--kind", "patch", "--sha", "d", "--out", str(out)]
    )

    assert code == 0
    line = json.loads(out.read_text())
    assert line["tag"] == "v0.1.1" and line["sha"] == "d"  # the release line is still written
    assert writes(gh, "POST", "/git/refs") and writes(gh, "POST", "/releases")
    assert "warning" in capsys.readouterr().out.lower()


def test_a_dry_run_does_not_check_the_list_at_all(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh = ReminderGitHub(LIST_BEHIND, issues=[issue(903, release.REMINDER)])
    out = tmp_path / "release.json"

    code = run_main(
        monkeypatch,
        gh,
        ["--kind", "patch", "--sha", "d", "--out", str(out), "--dry-run"],
    )

    assert code == 0
    assert [p for p in gh.reads if "/contents/" in p or "/issues" in p] == []
    assert [w for w in gh.writes if w[1].split("?")[0].startswith("/issues")] == []


def listed_versions(text: str) -> list[tuple[int, int, int]]:
    """The versions in the ``RELEASES`` block of ``text``, read with ``ast``, not by the product."""
    for node in ast.parse(text).body:
        targets = getattr(node, "targets", [])
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "RELEASES"
            for target in targets
        ):
            assert isinstance(node.value, ast.Dict)
            names = [
                key.value
                for key in node.value.keys
                if isinstance(key, ast.Constant) and isinstance(key.value, str)
            ]
            assert names and all(re.fullmatch(r"v\d+\.\d+\.\d+", name) for name in names)
            return sorted(
                tuple(int(part) for part in name[1:].split(".")) for name in names
            )
    raise AssertionError(f"no RELEASES in the text: {text[:80]!r}")


def spread_over_lines(text: str) -> str:
    """The same file with its ``RELEASES`` block written over several lines."""
    block = re.search(r"^RELEASES = \{(?P<body>.*?)\}", text, re.MULTILINE | re.DOTALL)
    assert block, "no RELEASES block to spread"
    entries = [entry.strip() for entry in block["body"].split(",") if entry.strip()]
    lines = "RELEASES = {\n" + "".join(f"    {entry},\n" for entry in entries) + "}"
    return text[: block.start()] + lines + text[block.end() :]


@pytest.mark.parametrize("layout", ["as-written", "several-lines"])
def test_the_release_list_of_the_checkout_is_read_also_over_several_lines(
    layout: str,
) -> None:
    written = REAL_LIST.read_text(encoding="utf-8")
    text = written
    listed = listed_versions(written)
    assert listed, f"{LIST_PATH} lists no release"
    if layout == "several-lines":
        text = spread_over_lines(written)
        assert listed_versions(text) == listed  # the same releases, only spread over lines
        assert len(text.splitlines()) > len(written.splitlines())
    names = [f"v{'.'.join(map(str, version))}" for version in listed]
    tags = {name: f"{index:040x}" for index, name in enumerate(names, start=1)}

    caught_up = ReminderGitHub(text, tags=tags)
    release.remind(caught_up, HEAD)
    assert caught_up.writes == []  # the list has every published release
    assert any(LIST_PATH in path for path in caught_up.reads)  # read from that file

    newer = (listed[-1][0], listed[-1][1], listed[-1][2] + 1)
    behind = ReminderGitHub(
        text, tags=tags | {f"v{'.'.join(map(str, newer))}": SHA_NEW}
    )
    release.remind(behind, HEAD)
    created = writes(behind, "POST", "/issues")
    assert len(created) == 1
    body = created[0][2]["body"]
    assert f"v{'.'.join(map(str, newer))}" in body and SHA_NEW in body
