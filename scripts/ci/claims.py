"""Handle new issue comments using the current assignment and labels on GitHub."""

import os
from urllib.parse import urlencode

from scripts.ci.gate import GitHub
from scripts.ci.labels import is_bot

CLAIMED = "status/claimed"
BLOCKERS = {"status/triage", "status/blocked", "status/needs-info"}
LIMIT = 3


def command(
    body: str, login: str, user_type: str, action: str, is_pr: bool
) -> str | None:
    if (
        action != "created"
        or is_pr
        or not login
        or is_bot({"user": {"login": login, "type": user_type}})
    ):
        return None
    text = body.strip()
    return text if text in {"/claim", "/unclaim"} else None


def at_limit(gh: GitHub, login: str) -> bool:
    query = urlencode({"state": "open", "assignee": login, "labels": CLAIMED})
    issues = gh.pages(f"/issues?{query}")
    return sum("pull_request" not in item for item in issues) >= LIMIT


def handle(gh: GitHub, number: int, login: str, cmd: str) -> str | None:
    path = f"/issues/{number}"
    issue = gh.call("GET", path)
    if "pull_request" in issue:
        return None
    owner = login.casefold() == gh.repo.split("/")[0].casefold()
    assigned = [a["login"] for a in issue["assignees"]]
    labels = {label["name"] for label in issue["labels"]}
    if cmd == "/unclaim":
        mine = [a for a in assigned if a.casefold() == login.casefold()]
        if not owner and not mine:
            return "Only the assignee or repository owner can release this issue."
        # Preserve other people's assignments on manually co-assigned issues.
        remove = assigned if owner else mine
        if remove:
            gh.call("DELETE", f"{path}/assignees", {"assignees": remove})
        if len(remove) == len(assigned) and CLAIMED in labels:
            gh.call("DELETE", f"{path}/labels/status%2Fclaimed")
        return "Released." if remove == assigned else "Removed your assignment."

    if issue["state"] != "open":
        return "Wait until this issue reopens before claiming it."
    if assigned:
        names = ", ".join(f"@{a}" for a in assigned)
        return f"Assigned to {names}. Wait for release with `/unclaim`."
    blocked = sorted(BLOCKERS & labels)
    if blocked:
        return f"Try again after these labels are removed: {', '.join(blocked)}."
    if not owner and at_limit(gh, login):
        return f"You have {LIMIT} or more open claims. Finish one or use `/unclaim` before claiming another."

    gh.call("POST", f"{path}/assignees", {"assignees": [login]})
    gh.call("POST", f"{path}/labels", {"labels": [CLAIMED]})
    current = gh.call("GET", path)
    if not any(a["login"].casefold() == login.casefold() for a in current["assignees"]):
        gh.call("DELETE", f"{path}/labels/status%2Fclaimed")
        return "GitHub did not assign you. Ask the owner to check your eligibility before retrying."
    return f"Assigned to @{login}. Comment `/unclaim` to release this issue."


def main() -> None:
    env = os.environ
    login = env["COMMENTER"]
    cmd = command(
        env["COMMENT_BODY"],
        login,
        env["USER_TYPE"],
        env["ACTION"],
        env["IS_PR"] == "true",
    )
    if cmd:
        gh = GitHub(env["GITHUB_REPOSITORY"], env["GITHUB_TOKEN"])
        number = int(env["ISSUE"])
        reply = handle(gh, number, login, cmd)
        if reply:
            gh.call("POST", f"/issues/{number}/comments", {"body": reply})


if __name__ == "__main__":
    main()
