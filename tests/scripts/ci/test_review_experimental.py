"""Pull requests into ``experimental`` get no automatic review; those into ``main`` do (#982).

Into ``experimental``, an independent reviewer in the Lab reads the exact commit. The gate neither
starts the automatic review nor waits for it, and its green must not read as a review. Everything
else it checks stays. Made-up pull requests and a fake GitHub only.
"""

from __future__ import annotations

import re
import time
import urllib.parse
from typing import Any

import pytest

from scripts.ci import gate, merge
from scripts.ci.gate import (
    AUTO_PENDING,
    AUTO_SUCCESS,
    CONTEXT,
    FINDINGS_STATUS,
    ISSUE_STATUS,
    LABEL,
    LIMITS_STATUS,
    NO_FORK_REVIEW,
    NO_REVIEW,
    OVERRIDE_SUCCESS,
    PROTECTED_STATUS,
    REVIEW_AUTHOR,
    REVIEW_CLEAN,
    REVIEW_HEADING,
    REVIEW_JOB,
    REVIEW_RERUNS,
    UNTRUSTED,
    GitHub,
    auto,
    guard,
    sweep,
)

SHA = "a" * 40
RUN_URL = "https://github.com/o/r/actions/runs/99"
REQUIRED = ["check", "hygiene"]
LAB, MAIN = "experimental", "main"
WITHIN = ("success", "within the automation limits")
# In this order: the first checks, a change of the target, checks that ran again, the review.
EARLY, RETARGETED, AGAIN = (f"2026-10-20T03:{minute}:00Z" for minute in (30, 40, 55))
CLEAN_REVIEW = {
    "user": {"login": REVIEW_AUTHOR},
    "body": f"{REVIEW_HEADING}\n\n{REVIEW_CLEAN}\n\n<!-- opencode-review:sha={SHA} -->",
    "submitted_at": "2026-10-20T04:05:00Z",
}
NOW = 1792470000.0  # 2026-10-20T04:20:00Z: long enough after the review run to repeat it.


def review_run(conclusion: str = "success", attempt: int = 1) -> dict[str, Any]:
    return {
        "id": 11,
        "display_title": f"OpenCode review of #7 at {SHA}",
        "status": "completed",
        "conclusion": conclusion,
        "run_attempt": attempt,
        "created_at": "2026-10-20T03:59:50Z",
        "run_started_at": "2026-10-20T04:00:00Z",
        "updated_at": "2026-10-20T04:06:00Z",
    }


def checks(started_at: str = EARLY, **conclusions: str | None) -> list[dict[str, Any]]:
    """The required checks, passed unless ``conclusions`` says otherwise; None leaves one out."""
    ended = {**dict.fromkeys(REQUIRED, "success"), **conclusions}
    return [
        {"name": name, "status": "completed", "conclusion": conclusion, "started_at": started_at}
        for name, conclusion in ended.items() if conclusion
    ]


def pull_into(base: str, author: str = "OWNER", body: str = "Refs #3") -> dict[str, Any]:
    return {
        "number": 7,
        "state": "open",
        "draft": False,
        "mergeable": True,
        "labels": [],
        "head": {"sha": SHA, "repo": {"id": 2, "fork": author == "NONE"}},
        "base": {"sha": "b" * 40, "ref": base},
        "user": {"login": "dev"},
        "author_association": author,
        "title": "A change",
        "body": body,
    }


class FakeGitHub(GitHub):
    """One open pull request; it records what the gate posts and every review it starts."""

    def __init__(self, pull: dict[str, Any]) -> None:
        super().__init__("o/r", "t")
        self.pr = pull
        self.entries = [{"filename": "server/src/teamup_server/health.py", "status": "modified"}]
        self.runs = checks()
        self.own_reviews: list[dict[str, Any]] = []
        self.own_review_runs: list[dict[str, Any]] = []
        self.events: list[dict[str, Any]] = []
        self.started: list[str] = []
        self.gates: list[tuple[str, str]] = []
        self.shown: dict[str, tuple[str, str]] = {}

    @property
    def gate(self) -> tuple[str, str]:
        return self.gates[-1] if self.gates else ("", "")

    def call(self, method: str, path: str, body: Any = None) -> Any:
        if path == f"/statuses/{SHA}":
            status = (body["state"], body["description"])
            if body["context"] == CONTEXT:
                self.gates.append(status)
            else:
                self.shown[body["context"]] = status
            return None
        if method == "POST" and path.startswith("/actions/"):
            self.started.append(path)  # A dispatch or a re-run, whatever makes it.
            return None
        if method == "DELETE" and path == f"/issues/7/labels/{LABEL}":
            self.pr = {**self.pr, "labels": []}
            return None
        raise AssertionError(f"unexpected call: {method} {path}")

    def pages(self, path: str, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        assert path.startswith("/issues/7/events"), path
        return self.events

    def role(self, user: str) -> str:
        return "admin" if user == "owner" else "none"

    def comment(self, number: int, text: str) -> None:
        pass

    def dispatch_review(self, number: int, sha: str, force: bool = False) -> None:
        self.started.append("dispatched")

    def pull(self, number: int, wait: bool = True) -> dict[str, Any]:
        return self.pr

    def open_pulls(self) -> list[dict[str, Any]]:
        return [self.pr]

    def open_pulls_with_head(self, sha: str) -> list[int]:
        return [7]

    def check_runs(self, sha: str) -> list[dict[str, Any]]:
        return self.runs

    def file_entries(self, number: int) -> list[dict[str, Any]]:
        return self.entries

    def files(self, number: int) -> list[str]:
        return [entry["filename"] for entry in self.entries]

    def reviews(self, number: int) -> list[dict[str, Any]]:
        return self.own_reviews

    def review_runs(self, sha: str) -> list[dict[str, Any]]:
        return self.own_review_runs

    def review_jobs(self, run_id: int) -> list[dict[str, Any]]:
        return [{
            "name": REVIEW_JOB, "status": "completed", "conclusion": "success",
            "started_at": "2026-10-20T04:01:00Z", "completed_at": "2026-10-20T04:05:30Z",
        }]

    def threads(self, number: int) -> list[dict[str, Any]]:
        return []

    def issue_comments(self, number: int, since: str) -> list[dict[str, Any]]:
        return []

    def issue(self, number: int) -> dict[str, Any] | None:
        return {"number": 3} if number == 3 else None

    def gate_description(self, sha: str) -> str:
        return self.gate[1]

    def status_of(self, sha: str, context: str) -> tuple[str, str]:
        return self.shown.get(context, ("", ""))

    def retarget(self, base: str, *, guarded: bool = True, at: str = RETARGETED) -> None:
        """What GitHub does when somebody changes the target: same commit, no new checks.

        Unless ``guarded``, the gate hasn't come to the event yet.
        """
        before = self.pr["base"]["ref"]
        self.pr = {**self.pr, "base": {**self.pr["base"], "ref": base}}
        self.events.append({"event": "base_ref_changed", "created_at": at})
        if guarded:
            event = {"action": "edited", "pull_request": self.pr, "changes": {"base": {"ref": {"from": before}}}}
            guard(self, event, REQUIRED, RUN_URL)

    def ready(self, at: str = EARLY) -> None:
        """A maintainer adds ``ready``."""
        self.pr = {**self.pr, "labels": [{"name": LABEL}]}
        self.events.append({
            "event": "labeled", "label": {"name": LABEL}, "actor": {"login": "owner"}, "created_at": at,
        })
        self._label("labeled")

    def unready(self) -> None:
        self.pr = {**self.pr, "labels": []}
        self._label("unlabeled")

    def _label(self, action: str) -> None:
        guard(self, {
            "action": action, "pull_request": self.pr, "label": {"name": LABEL}, "sender": {"login": "owner"},
        }, REQUIRED, RUN_URL)

    @property
    def has_ready(self) -> bool:
        return bool(self.pr["labels"])


@pytest.fixture(autouse=True)
def _clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(time, "time", lambda: NOW)


def judge(gh: FakeGitHub) -> None:
    """The gate after an event, then twice more from its schedule."""
    auto(gh, 7, REQUIRED, RUN_URL)
    sweep(gh, REQUIRED, RUN_URL)
    sweep(gh, REQUIRED, RUN_URL)


def assert_green_needs_the_lab(gh: FakeGitHub) -> None:
    state, text = gh.gate
    assert state == "success", text
    assert text not in (AUTO_SUCCESS, OVERRIDE_SUCCESS) and "review is clean" not in text
    assert re.search(r"\blab\b", text, re.IGNORECASE), text
    assert re.search(r"independent\b.*\breview", text, re.IGNORECASE), text
    assert len(text) < 140  # GitHub's limit; the gate cuts a longer text.


def assert_left_to_the_lab(gh: FakeGitHub) -> None:
    """Green without an automatic review, and nothing in it reads as if one took place."""
    assert gh.started == []
    assert_green_needs_the_lab(gh)
    state, text = gh.shown[FINDINGS_STATUS]
    assert state == "success", text  # "pending" would announce a review that never comes.
    assert re.search(r"\breview", text, re.IGNORECASE) and "`main`" in text, text
    assert "every finding is handled" not in text
    assert gh.shown[LIMITS_STATUS] == WITHIN


# --- 1 and 2: into experimental ------------------------------------------------------------------


def test_no_review_is_started_or_awaited_into_experimental():
    gh = FakeGitHub(pull_into(LAB))
    judge(gh)
    assert_left_to_the_lab(gh)
    assert len(gh.gates) == 1  # The schedule posts the same verdict only once.


@pytest.mark.parametrize("conclusion", ["success", "failure", "timed_out"])
@pytest.mark.parametrize("attempt", [1, REVIEW_RERUNS])
def test_earlier_review_runs_without_a_verdict_do_not_matter_into_experimental(attempt, conclusion):
    """As on pull request 985: the runs ended, some for the third time, and none left a review."""
    gh = FakeGitHub(pull_into(LAB))
    gh.own_review_runs = [review_run(conclusion, attempt)]
    judge(gh)
    assert_left_to_the_lab(gh)


def test_a_change_that_needs_no_automatic_review_still_needs_the_lab():
    """Into main such a change is exempt; its usual text would claim a clean review here."""
    gh = FakeGitHub(pull_into(LAB))
    gh.entries = [{"filename": "docs/assets/new.png", "status": "added"}]
    judge(gh)
    assert gh.started == []
    assert gh.gate[0] == "success"
    assert re.search(r"independent\b.*\breview", gh.gate[1], re.IGNORECASE), gh.gate[1]


def test_the_schedule_takes_the_green_back_when_a_check_runs_again():
    """The schedule judges only the gates it recognizes, and it does so by their text."""
    gh = FakeGitHub(pull_into(LAB))
    auto(gh, 7, REQUIRED, RUN_URL)
    assert gh.gate[0] == "success", gh.gate
    gh.runs[0] = {**gh.runs[0], "status": "in_progress", "conclusion": None}
    sweep(gh, REQUIRED, RUN_URL)
    assert gh.gate[0] == "pending"


# --- 3: what still blocks ------------------------------------------------------------------------

MANY = [{"filename": f"server/src/f{i}.py", "status": "modified"} for i in range(300)]


@pytest.mark.parametrize("base", [LAB, MAIN])
@pytest.mark.parametrize(
    ("change", "context", "text"),
    [
        ({"entries": MANY}, LIMITS_STATUS, "300 files or more"),
        ({"entries": [{"filename": "scripts/ci/gate.py", "status": "modified"}]},
         PROTECTED_STATUS, "protected path"),
        ({"entries": [{"filename": "tests/server/test_old.py", "status": "removed"}]},
         PROTECTED_STATUS, "deletes test"),
        ({"body": "No issue"}, ISSUE_STATUS, "no linked issue"),
    ],
    ids=["300-files", "protected-file", "deleted-test", "no-issue"],
)
def test_what_blocked_before_still_blocks(base, change, context, text):
    gh = FakeGitHub(pull_into(base, body=change.get("body", "Refs #3")))
    gh.entries = change.get("entries", gh.entries)
    # Into main, a clean review is there, so that nothing else can hold the pull request.
    gh.own_reviews, gh.own_review_runs = ([CLEAN_REVIEW], [review_run()]) if base == MAIN else ([], [])
    judge(gh)
    assert gh.gate[0] == "pending" and gh.gate[1].startswith(AUTO_PENDING)
    assert "review of this commit" not in gh.gate[1]
    assert gh.shown[context][0] == "failure"
    assert text in gh.shown[context][1]
    assert gh.started == []


@pytest.mark.parametrize("base", [LAB, MAIN])
@pytest.mark.parametrize("conclusion", ["failure", "cancelled", "skipped", None])
def test_a_required_check_that_did_not_pass_still_blocks(base, conclusion):
    gh = FakeGitHub(pull_into(base))
    gh.runs = checks(hygiene=conclusion)
    judge(gh)
    assert "success" not in [state for state, _ in gh.gates]
    if conclusion in ("skipped", None):
        assert gh.gate == ("pending", f"{AUTO_PENDING}`hygiene` has not run on this commit")
    assert gh.started == []


# --- 4: the target changes on the same commit ----------------------------------------------------


def test_from_experimental_to_main_the_review_is_required_and_started():
    gh = FakeGitHub(pull_into(LAB))
    judge(gh)
    assert_left_to_the_lab(gh)

    gh.retarget(MAIN)
    assert gh.gate[0] == "pending", "the green for experimental still counts for main"
    judge(gh)
    assert gh.gate[0] == "pending"  # The checks ran for the other target.
    assert gh.shown[FINDINGS_STATUS][0] == "pending"

    gh.runs = checks(AGAIN)
    auto(gh, 7, REQUIRED, RUN_URL)
    assert gh.started == ["dispatched"]
    assert gh.gate == ("pending", f"{AUTO_PENDING}{NO_REVIEW}; review requested")

    gh.own_reviews, gh.own_review_runs = [CLEAN_REVIEW], [review_run()]
    judge(gh)
    assert gh.gate == ("success", AUTO_SUCCESS)


@pytest.mark.parametrize("reviewed", [True, False])
def test_from_main_to_experimental_the_lab_reviews(reviewed):
    gh = FakeGitHub(pull_into(MAIN))
    if reviewed:
        gh.own_reviews, gh.own_review_runs = [CLEAN_REVIEW], [review_run()]
    auto(gh, 7, REQUIRED, RUN_URL)
    assert gh.gate[0] == ("success" if reviewed else "pending")
    gh.started.clear()

    gh.retarget(LAB)
    assert gh.gate[0] == "pending", "the green for main still counts for experimental"
    judge(gh)
    assert gh.gate[0] == "pending"

    gh.runs = checks(AGAIN)
    if reviewed:  # Read for the other target, so it's no evidence here.
        gh.own_reviews = [{**CLEAN_REVIEW, "submitted_at": "2026-10-20T03:35:00Z"}]
    judge(gh)
    assert_left_to_the_lab(gh)


# --- 5: main and forks as before -----------------------------------------------------------------


def test_into_main_the_review_is_still_started_once_and_awaited():
    gh = FakeGitHub(pull_into(MAIN))
    auto(gh, 7, REQUIRED, RUN_URL)
    assert gh.started == ["dispatched"]
    assert gh.gate == ("pending", f"{AUTO_PENDING}{NO_REVIEW}; review requested")
    assert gh.shown[FINDINGS_STATUS] == ("pending", "waiting for the OpenCode review of this commit")
    assert gh.shown[LIMITS_STATUS] == WITHIN


def test_into_main_a_run_without_a_review_is_still_repeated():
    gh = FakeGitHub(pull_into(MAIN))
    gh.own_review_runs = [review_run("failure")]
    gh.gates = [("pending", f"{AUTO_PENDING}{NO_REVIEW}")]
    sweep(gh, REQUIRED, RUN_URL)
    assert gh.started == ["/actions/runs/11/rerun"]


def test_into_main_the_limit_of_repeated_reviews_still_turns_red():
    gh = FakeGitHub(pull_into(MAIN))
    gh.own_review_runs = [review_run("failure", REVIEW_RERUNS)]
    judge(gh)
    assert gh.started == []
    assert gh.gate == ("pending", f"{AUTO_PENDING}{NO_REVIEW}")
    assert gh.shown[LIMITS_STATUS] == (
        "failure", f"the review re-ran {REVIEW_RERUNS} times without a verdict"
    )


def test_into_main_a_clean_review_still_turns_the_gate_green():
    gh = FakeGitHub(pull_into(MAIN))
    gh.own_reviews, gh.own_review_runs = [CLEAN_REVIEW], [review_run()]
    judge(gh)
    assert gh.gates == [("success", AUTO_SUCCESS)]
    assert gh.shown[FINDINGS_STATUS] == ("success", "every finding is handled")


@pytest.mark.parametrize("base", [LAB, MAIN])
def test_a_fork_still_waits_for_a_maintainer(base):
    gh = FakeGitHub(pull_into(base, author="NONE"))
    judge(gh)
    assert gh.started == []
    assert gh.gates == [("pending", f"{AUTO_PENDING}{UNTRUSTED}"[:140])]
    assert gh.shown[FINDINGS_STATUS] == ("success", NO_FORK_REVIEW[:140])
    assert gh.shown[LIMITS_STATUS] == WITHIN


# --- 6: `ready` -----------------------------------------------------------------------------------


def test_ready_into_experimental_does_not_replace_the_review_in_the_lab():
    gh = FakeGitHub(pull_into(LAB))
    gh.ready()
    assert_green_needs_the_lab(gh)
    judge(gh)
    assert len(gh.gates) == 1  # The same verdict is posted only once.
    assert gh.started == [] and gh.has_ready
    assert gh.gate[1] == gate.BRANCH_OVERRIDE_SUCCESS != gate.BRANCH_SUCCESS


@pytest.mark.parametrize("base", [LAB, MAIN])
def test_the_target_and_not_the_author_decides_what_ready_says(base):
    """A maintainer adds `ready` to a pull request from a fork."""
    gh = FakeGitHub(pull_into(base, author="NONE"))
    gh.ready()
    assert gh.started == [] and gh.has_ready
    if base == LAB:
        assert_green_needs_the_lab(gh)
        assert gh.gate[1] == gate.BRANCH_OVERRIDE_SUCCESS
    else:
        assert gh.gate == ("success", OVERRIDE_SUCCESS)


def test_ready_into_main_is_as_before():
    gh = FakeGitHub(pull_into(MAIN))
    gh.ready()
    judge(gh)
    assert gh.gates == [("success", OVERRIDE_SUCCESS)]
    assert gh.started == [] and gh.has_ready


@pytest.mark.parametrize(("base", "other"), [(LAB, MAIN), (MAIN, LAB)])
def test_ready_ends_when_the_target_changes(base, other):
    gh = FakeGitHub(pull_into(base))
    gh.ready()
    assert gh.gate[0] == "success"
    gh.retarget(other)
    assert gh.gate[0] == "pending" and not gh.has_ready
    judge(gh)
    assert gh.gate[0] == "pending"

    gh.runs = checks(AGAIN)
    auto(gh, 7, REQUIRED, RUN_URL)
    if other == LAB:
        assert_left_to_the_lab(gh)
    else:
        assert gh.started == ["dispatched"]
        assert gh.gate == ("pending", f"{AUTO_PENDING}{NO_REVIEW}; review requested")
        gh.ready(AGAIN)  # Added for this target, it counts.
        assert gh.gate == ("success", OVERRIDE_SUCCESS) and merged(gh) == [7]


def test_an_old_ready_is_no_green_for_main_before_the_gate_has_seen_the_new_target():
    """A test that ends in between makes the gate judge the pull request while it has the label."""
    gh = FakeGitHub(pull_into(LAB))
    gh.ready()
    gh.retarget(MAIN, guarded=False)
    gh.runs = checks(AGAIN)
    auto(gh, 7, REQUIRED, RUN_URL)
    assert gh.gate != ("success", OVERRIDE_SUCCESS), "a `ready` for experimental counts for main"
    assert merged(gh) == []


def test_ready_in_the_same_second_as_the_target_change_is_ambiguous():
    gh = FakeGitHub(pull_into(LAB))
    gh.ready(RETARGETED)
    gh.retarget(MAIN, guarded=False)
    gh.runs = checks(AGAIN)
    auto(gh, 7, REQUIRED, RUN_URL)
    assert gh.gate[0] == "pending"
    assert merged(gh) == []


def test_ready_one_second_after_the_target_change_counts():
    gh = FakeGitHub(pull_into(LAB))
    gh.retarget(MAIN, guarded=False)
    gh.ready("2026-10-20T03:40:01Z")
    gh.runs = checks(AGAIN)
    auto(gh, 7, REQUIRED, RUN_URL)
    assert gh.gate == ("success", OVERRIDE_SUCCESS)
    assert merged(gh) == [7]


@pytest.mark.parametrize("renewed", [False, True])
def test_only_ready_after_the_last_of_several_target_changes_counts(renewed):
    gh = FakeGitHub(pull_into(LAB))
    gh.ready(EARLY)
    gh.retarget(MAIN, guarded=False, at="2026-10-20T03:32:00Z")
    gh.unready()
    gh.retarget(LAB, guarded=False, at="2026-10-20T03:34:00Z")
    gh.ready("2026-10-20T03:36:00Z")
    gh.retarget(MAIN, guarded=False)
    if renewed:
        gh.unready()
        gh.ready("2026-10-20T03:42:00Z")
    gh.runs = checks(AGAIN)
    auto(gh, 7, REQUIRED, RUN_URL)
    assert gh.gate[0] == ("success" if renewed else "pending")
    assert merged(gh) == ([7] if renewed else [])


def test_both_routes_after_each_other_always_have_the_text_of_the_target():
    gh = FakeGitHub(pull_into(LAB))
    auto(gh, 7, REQUIRED, RUN_URL)
    assert_left_to_the_lab(gh)
    automatic = gh.gate
    gh.ready()
    assert_green_needs_the_lab(gh)
    assert gh.gate != automatic
    gh.unready()
    assert gh.gate == automatic

    gh.retarget(MAIN)
    gh.runs = checks(AGAIN)
    gh.own_reviews, gh.own_review_runs = [CLEAN_REVIEW], [review_run()]
    auto(gh, 7, REQUIRED, RUN_URL)
    assert gh.gate == ("success", AUTO_SUCCESS)
    gh.ready(AGAIN)
    assert gh.gate == ("success", OVERRIDE_SUCCESS)
    gh.unready()
    assert gh.gate == ("success", AUTO_SUCCESS)


@pytest.mark.parametrize("seen", ["guard", "schedule"])
def test_a_green_from_a_ready_that_is_gone_ends_with_the_change_to_main(seen):
    """The gate's run for the removed label was lost, so its green is all that is left."""
    gh = FakeGitHub(pull_into(LAB))
    gh.ready()
    assert_green_needs_the_lab(gh)
    gh.pr = {**gh.pr, "labels": []}
    gh.retarget(MAIN, guarded=seen == "guard")
    if seen == "schedule":
        sweep(gh, REQUIRED, RUN_URL)
    assert gh.gate[0] == "pending", gh.gate


# --- 7: the merger ---------------------------------------------------------------------------------


class FakeMerger(GitHub):
    """Open pull requests with green checks; it answers a list request by its own filter."""

    def __init__(self, *pulls: dict[str, Any], green: str, state: str = "success") -> None:
        super().__init__("o/r", "t")
        self.pulls = {pull["number"]: pull for pull in pulls}
        self.gates = {pull["head"]["sha"]: (state, green) for pull in pulls}
        self.merged: list[int] = []
        self.after_read: tuple[str, str] | None = None

    def check_runs(self, sha: str) -> list[dict[str, Any]]:
        return checks()

    def call(self, method: str, path: str, body: Any = None) -> Any:
        url = urllib.parse.urlsplit(path)
        query = dict(urllib.parse.parse_qsl(url.query))
        if method == "PUT" and url.path.endswith("/merge"):
            self.merged.append(int(url.path.split("/")[2]))
            return None
        assert method == "GET", f"unexpected write: {method} {path}"
        if url.path == "/pulls":
            wanted = query.get("base")
            found = [p for p in self.pulls.values() if wanted in (None, p["base"]["ref"])]
            return found if query.get("page", "1") == "1" else []
        if url.path.startswith("/pulls/"):
            return self.pulls[int(url.path.split("/")[2])]
        if url.path.endswith(("/status", "/statuses")):
            sha = url.path.split("/")[2]
            state, text = self.gates[sha]
            if self.after_read is not None:
                self.gates[sha] = self.after_read
                self.after_read = None
            found = [{"context": CONTEXT, "state": state, "description": text, "updated_at": AGAIN}]
            return {"statuses": found} if url.path.endswith("/status") else found
        raise AssertionError(f"unexpected call: {method} {path}")

    def steps(self, **options: Any) -> list[merge.Step]:
        return merge.plan(merge.facts(self, REQUIRED), **options)

    def take(self, steps: list[merge.Step]) -> list[int]:
        merge.apply(self, steps, RUN_URL, required=REQUIRED)
        return self.merged


def merged(gh: FakeGitHub) -> list[int]:
    """What the merger does with the pull request and the gate exactly as they are."""
    state, text = gh.gate
    merger = FakeMerger(gh.pr, green=text, state=state)
    return merger.take(merger.steps())


def numbered(number: int, base: str) -> dict[str, Any]:
    return {**pull_into(base), "number": number, "head": {"sha": f"{number:040x}"}}


@pytest.fixture(params=["automatic", "ready"])
def lab_green(request) -> str:
    """The text of a green gate as the gate itself writes it into experimental, on each route."""
    gh = FakeGitHub(pull_into(LAB))
    if request.param == "ready":
        gh.ready()
    else:
        auto(gh, 7, REQUIRED, RUN_URL)
    assert gh.gate[0] == "success"
    return gh.gate[1]


main_green = pytest.mark.parametrize("green", [AUTO_SUCCESS, OVERRIDE_SUCCESS], ids=["automatic", "ready"])


@pytest.mark.parametrize("text", ["Future gate verdict", ""], ids=["unknown", "empty"])
@pytest.mark.parametrize("stage", ["plan", "final"])
def test_unrecognized_success_never_authorizes_a_merge_into_main(text, stage):
    pr = numbered(5, MAIN)
    gh = FakeMerger(pr, green=AUTO_SUCCESS)
    if stage == "plan":
        gh.gates[pr["head"]["sha"]] = ("success", text)
        assert gh.steps() == []
    else:
        steps = gh.steps()
        assert [step.number for step in steps] == [5]
        gh.gates[pr["head"]["sha"]] = ("success", text)
        assert gh.take(steps) == []


def test_lab_green_replaced_by_pending_cannot_enter_the_main_plan(lab_green):
    gh = FakeMerger(numbered(5, MAIN), green=lab_green)
    gh.after_read = ("pending", AUTO_PENDING)
    assert gh.steps() == []


def test_lab_green_replaced_by_pending_cannot_pass_the_final_merge_check(lab_green):
    pr = numbered(5, MAIN)
    gh = FakeMerger(pr, green=AUTO_SUCCESS)
    steps = gh.steps()
    assert [step.number for step in steps] == [5]
    gh.gates[pr["head"]["sha"]] = ("success", lab_green)
    gh.after_read = ("pending", AUTO_PENDING)
    assert gh.take(steps) == []


@main_green
def test_a_fresh_main_green_after_pending_allows_merge(green):
    gh = FakeMerger(numbered(5, MAIN), state="pending", green=AUTO_PENDING)
    gh.after_read = ("success", green)
    assert gh.steps() == []
    assert gh.take(gh.steps()) == [5]


@main_green
def test_the_merger_takes_only_pull_requests_into_main(green):
    gh = FakeMerger(numbered(5, LAB), numbered(6, MAIN), green=green)
    assert gh.take(gh.steps()) == [6]


@pytest.mark.parametrize("frozen", [False, True])
def test_the_merger_never_plans_a_green_from_experimental_for_main(lab_green, frozen):
    """The target has changed, and the gate hasn't judged the pull request again yet."""
    gh = FakeMerger(numbered(5, LAB), numbered(6, MAIN), green=lab_green)
    assert gh.steps(frozen=frozen) == []

    gh.gates[numbered(6, MAIN)["head"]["sha"]] = ("success", OVERRIDE_SUCCESS)
    assert gh.take(gh.steps(frozen=frozen)) == [6]  # With a fresh one for main it does.


@main_green
def test_the_merger_stops_when_the_green_is_from_experimental_after_its_plan(green, lab_green):
    gh = FakeMerger(numbered(5, MAIN), numbered(6, MAIN), green=green)
    steps = gh.steps()
    assert [step.number for step in steps] == [5, 6]
    gh.gates[numbered(5, MAIN)["head"]["sha"]] = ("success", lab_green)
    assert gh.take(steps) == [6]


@main_green
def test_the_merger_stops_when_the_target_becomes_experimental_after_its_plan(green):
    gh = FakeMerger(numbered(5, MAIN), green=green)
    steps = gh.steps()
    assert [step.number for step in steps] == [5]
    gh.pulls[5] = numbered(5, LAB)
    assert gh.take(steps) == []


@pytest.mark.parametrize("route", ["automatic", "ready"])
def test_nothing_merges_between_the_change_to_main_and_the_new_verdict(route):
    gh = FakeGitHub(pull_into(LAB))
    gh.ready() if route == "ready" else judge(gh)
    assert gh.gate[0] == "success" and merged(gh) == []
    gh.retarget(MAIN, guarded=False)
    assert merged(gh) == []
