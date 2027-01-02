"""Shared scope and proof checks for untrusted fork changes. No PR code is run."""

import hashlib
import json
import re
from datetime import UTC, datetime, timedelta

# One definition of a changed target branch for every part of the merge gate (#1020, F10).
# GitHub records a retarget by hand as ``base_ref_changed`` and an automatic one, for example
# when the base branch is deleted, as ``automatic_base_ref_changed``. Either changes what a
# ``ready`` label or a scope decision vouched for. The trusted workflow directories fetch
# explicit file lists, so the definition lives in this module, which they already fetch.
TARGET_CHANGE_EVENTS = frozenset({"base_ref_changed", "automatic_base_ref_changed"})


def changes_target(event: dict) -> bool:
    """Whether one issue event changes the pull request's target branch."""
    return event.get("event") in TARGET_CHANGE_EVENTS


MAINTAINER_ROLES = frozenset({"admin", "maintain"})
HOLD_NAMES = frozenset({"pr/hold", "hold"})
LABEL = "ci/accepted"
BOT = "github-actions[bot]"
MARK = "<!-- teamup-admission "
WORKFLOW = "/actions/workflows/pr.yml"
SENSITIVE = re.compile(
    r"login|account|binding|auth|credential|token|password|security|permission|session|secret|migration|"
    r"install|release|backup|restore|exec|remote|wake|deploy|\.lock$|package\.json$",
    re.IGNORECASE,
)


class Pause(Exception):
    """A decision safe to display to the contributor."""


def require(ok, reason):
    if not ok:
        raise Pause(reason)


def scope_digest(pr, files, grant):
    paths = sorted(
        {f[k] for f in files for k in ("filename", "previous_filename") if k in f}
    )
    head = pr["head"]
    data = [
        grant["id"],
        pr["number"],
        pr["user"]["id"],
        head["repo"]["id"],
        head["ref"],
        pr["base"]["ref"],
        paths,
    ]
    return hashlib.sha256(json.dumps(data).encode()).hexdigest()


def grant_for(gh, pr):
    labels = {item["name"] for item in pr["labels"]}
    require(LABEL in labels, "Waiting for a maintainer to accept the scope.")
    require(not labels & HOLD_NAMES, "Processing paused by a maintainer.")
    events = gh.pages(f"/issues/{pr['number']}/events")
    require(len(events) < 3000, "Too much history for automatic approval.")
    changes = [
        e
        for e in events
        if e["event"] in ("labeled", "unlabeled")
        and e.get("label", {}).get("name") == LABEL
    ]
    require(
        changes and changes[-1]["event"] == "labeled", "Waiting for a fresh acceptance."
    )
    grant = changes[-1]
    require(
        gh.role(grant["actor"]["login"]) in MAINTAINER_ROLES,
        "Only admins and maintainers can admit a contribution.",
    )
    require(
        not any(
            (changes_target(e) or e["event"] in ("closed", "reopened"))
            and e["created_at"] >= grant["created_at"]
            for e in events
        ),
        "Please request a new scope decision after reopening or retargeting.",
    )
    age = datetime.now(UTC) - datetime.fromisoformat(grant["created_at"])
    require(
        age < timedelta(days=7), "Acceptance expired. Please request another review."
    )
    return grant


def changed_files(gh, pr):
    # Bind the diff to immutable endpoints even if a push races this request.
    base, head = pr["base"]["sha"], pr["head"]["sha"]
    return gh.call("GET", f"/compare/{base}...{head}?per_page=1")["files"]


GUIDES = re.compile(
    r"(?:(?:README|CONTRIBUTING|docs/README|docs/modules/quickstart)(?:\.zh-CN)?"
    r"|docs/tutorials/[A-Za-z0-9][A-Za-z0-9_.-]*)\.md"
)


def low_risk(files):
    """Allow a small, complete text patch only in public reader guides."""
    return (
        0 < len(files) <= 6
        and sum(f["changes"] for f in files) <= 200
        and all(
            GUIDES.fullmatch(f["filename"])
            and not SENSITIVE.search(f["filename"])
            and f["status"] in ("added", "modified")
            and "previous_filename" not in f
            and f.get("patch")
            and f["changes"] > 0
            and sum(line.startswith(("+", "-")) for line in f["patch"].splitlines())
            == f["changes"]
            for f in files
        )
    )


def review_context(number):
    return f"Fork review #{number}"


def review_digest(scope, head, base, run):
    evidence = ["guide-v1", scope, head, base, run["id"], run["run_attempt"]]
    return hashlib.sha256(json.dumps(evidence).encode()).hexdigest()


def verify_tree(gh, pr, files):
    """The proposed merge must change only the reviewed regular blobs."""

    def leaves(sha):
        data = gh.call("GET", f"/git/trees/{sha}?recursive=1")
        require(not data["truncated"], "Incomplete tree. A maintainer must review.")
        return {
            entry["path"]: (entry["mode"], entry["sha"])
            for entry in data["tree"]
            if entry["type"] != "tree"
        }

    merge = gh.call("GET", f"/git/commits/{pr['merge_commit_sha']}")
    base = pr["base"]["sha"]
    require(
        [parent["sha"] for parent in merge["parents"]] == [base, pr["head"]["sha"]],
        "The merge parents changed. Sync main.",
    )
    before, after = leaves(base), leaves(merge["tree"]["sha"])
    changed = {
        p: after.get(p)
        for p in before.keys() | after.keys()
        if before.get(p) != after.get(p)
    }
    expected = {f["filename"]: ("100644", f["sha"]) for f in files}
    require(
        changed == expected
        and all(p not in before or before[p][0] == "100644" for p in expected),
        "The merge changes more than the reviewed regular files. A maintainer must review.",
    )


def verify_review(gh, pr, files, grant, run):
    number, head, base = pr["number"], pr["head"]["sha"], pr["base"]["sha"]
    status = next(
        (
            s
            for s in gh.pages(f"/commits/{head}/statuses")
            if s["context"] == review_context(number)
        ),
        {},
    )
    digest = review_digest(scope_digest(pr, files, grant), head, base, run)
    require(
        (status.get("creator") or {}).get("login") == BOT
        and status.get("state") == "success"
        and status.get("description") == digest,
        "Waiting for a clean AI review of this exact fork revision and CI run.",
    )
    prefix = f"https://github.com/{gh.repo}/actions/runs/"
    match = re.fullmatch(
        re.escape(prefix) + r"([1-9][0-9]*)", status.get("target_url") or ""
    )
    require(match, "Missing trusted fork review source.")
    source = f"/actions/runs/{match[1]}"
    queue = gh.call("GET", source)
    require(
        queue["event"] == "workflow_run"
        and queue["head_branch"] == "main"
        and queue["head_sha"] == base
        and queue["repository"]["full_name"] == gh.repo
        and queue["path"] == ".github/workflows/gate-queue.yml"
        and any(
            j["name"] == "3 · Advisory fork review" and j["conclusion"] == "success"
            for j in gh.pages(source + "/jobs", key="jobs")
        ),
        "Waiting for the trusted fork review job on current main.",
    )
