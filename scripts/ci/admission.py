"""Admit native fork CI runs using trusted metadata only."""

import json
import os
import re
import time
from pathlib import Path
from urllib.parse import urlencode

from scripts.ci.fork_policy import (
    BOT,
    LABEL,
    MARK,
    SENSITIVE,
    WORKFLOW,
    Pause,
    changed_files,
    grant_for,
    require,
    scope_digest,
)
from scripts.ci.gate import (
    GitHub,
    load_policy,
    native_fork_run,
    routing_problems,
)
from scripts.ci.target_events import changes_target


def scope(pr, files, grant):
    require(
        0 < len(files) == pr["changed_files"] <= 25
        and sum(f["changes"] for f in files) <= 1000
        and not routing_problems(files, load_policy()),
        "Protected, incomplete or large changes need manual review.",
    )
    paths = sorted(
        {f[k] for f in files for k in ("filename", "previous_filename") if k in f}
    )
    require(
        all(
            p.startswith(("docs/", "tests/", "client/", "server/", "plugin/"))
            or p
            in (
                "README.md",
                "README.zh-CN.md",
                "CONTRIBUTING.md",
                "CONTRIBUTING.zh-CN.md",
            )
            for p in paths
        ),
        "This area needs manual review.",
    )
    return scope_digest(pr, files, grant)


def select_run(pr, runs, grant, workflow_id):
    head = pr["head"]
    prefix = f"CI #{pr['number']} at "
    history = [r for r in runs if native_fork_run(pr, r, workflow_id)]
    require(
        len(runs) < 100
        and len({r["id"] for r in history if r["created_at"] >= grant["created_at"]})
        < 8,
        "CI budget reached. Please request a fresh acceptance.",
    )
    current = [
        r
        for r in history
        if r["head_sha"] == head["sha"]
        and (
            r["display_title"] == prefix + pr["base"]["sha"]
            or (
                r["conclusion"] == "action_required"
                and r["display_title"] == pr["title"]
            )
        )
    ]
    if current:
        return max(current, key=lambda r: r["id"])
    return None


def github_tree(gh, sha):
    tree = gh.call("GET", f"/git/trees/{sha}")
    require(not tree["truncated"], "Cannot verify the workflow tree.")
    return next(entry["sha"] for entry in tree["tree"] if entry["path"] == ".github")


def approve(gh, pr, grant):
    number = pr["number"]
    workflow_id = gh.call("GET", WORKFLOW)["id"]
    query = urlencode(
        {"event": "pull_request", "branch": pr["head"]["ref"], "per_page": 100}
    )
    for retry in range(4):
        if retry:
            time.sleep(5)
        runs = gh.call("GET", f"{WORKFLOW}/runs?{query}")["workflow_runs"]
        run = select_run(pr, runs, grant, workflow_id)
        if run:
            break
    require(run, "No matching run for current main. Sync main and push a new revision.")
    if run["conclusion"] != "action_required":
        return "See **Checks** for results. Push fixes to this branch."
    require(run["run_attempt"] == 1, "Reruns need manual approval.")
    # Until GitHub evaluates run-name, the display title is contributor-controlled.
    # Reject ambiguous PR ancestry even if the title mimics a canonical run name.
    head = pr["head"]
    source = f"{head['repo']['owner']['login']}:{head['ref']}"
    pulls = gh.pages("/pulls?" + urlencode({"state": "all", "head": source}))
    events = gh.pages(f"/issues/{number}/events")
    require(
        len(pulls) == 1
        and pulls[0]["number"] == number
        and run["created_at"] >= pr["created_at"]
        and not any(changes_target(e) for e in events),
        "Ambiguous source history. Please request manual workflow approval.",
    )
    merge = gh.call("GET", f"/git/commits/{pr['merge_commit_sha']}")
    require(
        [parent["sha"] for parent in merge["parents"]]
        == [pr["base"]["sha"], pr["head"]["sha"]]
        and github_tree(gh, merge["tree"]["sha"])
        == github_tree(gh, pr["base"]["sha"])
        == github_tree(gh, head["sha"]),
        "The merge revision or workflow tree changed. Please sync main.",
    )
    latest = gh.pull(number, wait=False)
    require(
        latest["head"]["sha"] == pr["head"]["sha"]
        and latest["head"]["ref"] == head["ref"]
        and (latest["head"]["repo"] or {}).get("id") == head["repo"]["id"]
        and latest["base"]["ref"] == "main"
        and latest["base"]["sha"] == pr["base"]["sha"]
        and latest["state"] == "open"
        and latest["mergeable"] is True
        and grant_for(gh, latest)["id"] == grant["id"],
        "The PR changed. Waiting for reassessment.",
    )
    require(
        gh.call("GET", "/git/ref/heads/main")["object"]["sha"] == pr["base"]["sha"],
        "Main advanced. Sync main and push a new revision.",
    )
    gh.call("POST", f"/actions/runs/{run['id']}/approve")
    return "CI approved. Check **Checks** and push fixes to this branch."


def anchor_of(previous):
    if previous:
        match = re.match(re.escape(MARK) + r"([0-9a-f]{40}) -->", previous["body"])
        if match:
            return match[1]
    return "-"


def confirmed(gh, number, anchor, digest):
    context = f"CI admission #{number}"
    return anchor != "-" and any(
        s["creator"]["login"] == BOT
        and s["context"] == context
        and s["description"] == digest
        and s["state"] == "success"
        for s in gh.pages(f"/commits/{anchor}/statuses")
    )


def process(gh, event):
    original = event["pull_request"]
    number = original["number"]
    pr = gh.pull(number)
    if (
        pr["state"] != "open"
        or pr["base"]["ref"] != "main"
        or not pr["head"]["repo"]
        or not pr["head"]["repo"]["fork"]
        or pr["head"]["sha"] != original["head"]["sha"]
    ):
        return
    path = f"/issues/{number}/comments"
    previous = next(
        (
            c
            for c in gh.pages(path)
            if c["user"]["login"] == BOT and c["body"].startswith(MARK)
        ),
        None,
    )
    anchor = anchor_of(previous)
    try:
        grant = grant_for(gh, pr)
        require(pr["mergeable"] is True, "Resolve conflicts and push again.")
        files = changed_files(gh, pr)
        digest = scope(pr, files, grant)
        context = f"CI admission #{number}"
        if (
            event["action"] == "labeled"
            and event["label"]["name"] == LABEL
            and event["sender"]["id"] == grant["actor"]["id"]
        ):
            anchor = pr["head"]["sha"]
            gh.call(
                "POST",
                f"/statuses/{anchor}",
                {"context": context, "state": "success", "description": digest},
            )
        else:
            require(
                confirmed(gh, number, anchor, digest),
                "Scope changed or acceptance missing. Please request a fresh decision.",
            )
        require(
            not any(
                SENSITIVE.search(f[key])
                for f in files
                for key in ("filename", "previous_filename")
                if key in f
            ),
            "Sensitive files need manual workflow approval for each revision. "
            "After approval, follow the results in **Checks**.",
        )
        try:
            message = approve(gh, pr, grant)
        except OSError:
            message = "GitHub could not confirm approval. Please ask a maintainer to check the run."
            print(message)
    except Pause as exc:
        message = str(exc)
    body = (
        f"{MARK}{anchor} -->\nThanks for contributing! **Fork CI** · "
        f"`{pr['head']['sha'][:8]}`\n\n{message}\n\n"
        "Small guide updates may merge after CI and a clean AI review. Other changes need `ready`. "
        "[Contribution guide](https://github.com/"
        + gh.repo
        + "/blob/main/CONTRIBUTING.md)"
    )
    if not previous:
        gh.call("POST", path, {"body": body})
    elif previous["body"] != body:
        gh.call("PATCH", f"/issues/comments/{previous['id']}", {"body": body})


if __name__ == "__main__":
    process(
        GitHub(os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_TOKEN"]),
        json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text()),
    )
