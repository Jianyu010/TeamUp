"""Dispatch TeamUp model jobs and consume only the result of the dispatched run."""

from __future__ import annotations

import argparse
import http.client
import io
import json
import os
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from typing import Any

from scripts.ci.gate import GitHub, load_policy

WORKER = "Jianyu010/teamup-model-worker"
API = "https://api.github.com"
MAX_RESULT = 4 * 1024 * 1024
TIMEOUT = {"review": 35 * 60, "weekly": 105 * 60, "label": 6 * 60}


def worker_api(token: str, path: str, data: bytes | None = None) -> bytes:
    request = urllib.request.Request(f"{API}/repos/{WORKER}{path}", data=data)
    request.add_header("Accept", "application/vnd.github+json")
    request.add_header("Content-Type", "application/json")
    request.add_header("X-GitHub-Api-Version", "2026-03-10")
    request.add_unredirected_header("Authorization", f"Bearer {token}")
    # A dispatch might have succeeded before its response was lost. Only retry reads.
    attempts = 1 if data is not None else 3
    for attempt in range(attempts):
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                result = response.read(MAX_RESULT + 1)
            break
        except urllib.error.HTTPError as error:
            if attempt == attempts - 1 or error.code not in {
                404,
                429,
                500,
                502,
                503,
                504,
            }:
                raise
        except (urllib.error.URLError, TimeoutError):
            if attempt == attempts - 1:
                raise
        time.sleep(2**attempt)
    if len(result) > MAX_RESULT:
        raise ValueError("model worker response exceeds the size limit")
    return result


def artifact_json(archive: bytes) -> dict[str, Any]:
    with zipfile.ZipFile(io.BytesIO(archive)) as source:
        if source.namelist() != ["result.json"]:
            raise ValueError("model worker artifact must contain only result.json")
        if source.getinfo("result.json").file_size > MAX_RESULT:
            raise ValueError("model worker result exceeds the size limit")
        value = json.loads(source.read("result.json"))
    if not isinstance(value, dict):
        raise TypeError("model worker result is not a JSON object")
    return value


class WeeklyTimeout(TimeoutError):
    def __init__(self, run_id: int, reason: str):
        self.reason = reason
        super().__init__(f"private weekly run {run_id}: {reason}")


def result(kind: str, **inputs: str) -> dict[str, Any]:
    token = os.environ.get("TEAMUP_MODEL_WORKER_TOKEN")
    if not token:
        raise RuntimeError("TEAMUP_MODEL_WORKER_TOKEN is required")
    request = f"{os.environ['GITHUB_RUN_ID']}-{os.environ['GITHUB_RUN_ATTEMPT']}"
    params = {"kind": kind, "request": request, **inputs}
    payload = json.dumps({"ref": "main", "inputs": params}).encode()
    dispatch = json.loads(
        worker_api(token, "/actions/workflows/model.yml/dispatches", payload)
    )
    run_id = int(dispatch["workflow_run_id"])
    deadline = time.monotonic() + TIMEOUT[kind]
    started = False
    queued_since = None
    while time.monotonic() < deadline:
        run = json.loads(worker_api(token, f"/actions/runs/{run_id}"))
        if run["status"] == "completed":
            if run["conclusion"] != "success":
                raise RuntimeError(
                    f"private {kind} run {run_id} concluded {run['conclusion']}"
                )
            break
        if kind == "weekly":
            started |= run["status"] == "in_progress"
            if not started and run["status"] == "queued":
                now = time.monotonic()
                if queued_since is None:
                    queued_since = now
                if now - queued_since >= 15 * 60:
                    # The collector is ending. Cancel only this dispatch, once,
                    # even if it starts between the last poll and cancellation.
                    try:
                        worker_api(token, f"/actions/runs/{run_id}/cancel", b"{}")
                    except (OSError, ValueError, http.client.HTTPException):
                        print(
                            "::warning::Weekly cancellation unconfirmed. Check the private queue."
                        )
                    raise WeeklyTimeout(run_id, "queued_timeout")
            else:
                queued_since = None
        time.sleep(15)
    else:
        if kind == "weekly" and started:
            raise WeeklyTimeout(run_id, "running_timeout")
        raise TimeoutError(f"private {kind} run {run_id} did not finish")
    artifacts = json.loads(worker_api(token, f"/actions/runs/{run_id}/artifacts"))[
        "artifacts"
    ]
    matches = [
        a
        for a in artifacts
        if a["name"] == f"model-result-{request}" and not a["expired"]
    ]
    if len(matches) != 1:
        raise ValueError(
            f"private {kind} run {run_id} did not produce one matching result"
        )
    artifact_id = int(matches[0]["id"])
    return artifact_json(worker_api(token, f"/actions/artifacts/{artifact_id}/zip"))


def review_payload(value: dict[str, Any], sha: str) -> dict[str, Any]:
    if value.get("commit_id") != sha:
        raise ValueError("worker review was not produced for the requested head")
    if value.get("event") != "COMMENT" or not isinstance(value.get("body"), str):
        raise ValueError("worker must produce a comment review")
    comments = value.get("comments", [])
    if not isinstance(comments, list):
        raise TypeError("worker review comments must be an array")
    return {
        "commit_id": sha,
        "event": "COMMENT",
        "body": value["body"],
        "comments": comments,
    }


REVIEWED_BASES = ("main", "experimental")
TRUSTED_AUTHORS = ("OWNER", "MEMBER", "COLLABORATOR")


def no_review_reason(pull: dict[str, Any]) -> tuple[str, bool]:
    """Why the private run ended without a review, and whether any run could give one."""
    base = str((pull.get("base") or {}).get("ref") or "")
    if base not in REVIEWED_BASES:
        return (
            f"the base branch is `{base}`; the robot reviews `main` and `experimental`",
            True,
        )
    if pull.get("draft"):
        # Not permanent: the same head is reviewed once the pull request is ready.
        return "the pull request is a draft", False
    if pull.get("author_association") not in TRUSTED_AUTHORS:
        return "the author is not a collaborator", True
    return "the private review run ended without a review", False


def no_review_body(sha: str, reason: str, never: bool) -> str:
    """The statement the gate reads: a marker for it, then one line for people."""
    return (
        f"<!-- opencode-review:none sha={sha} never={int(never)} -->\n"
        f"No OpenCode review ran for this commit: {reason}"
    )


def publish_review(gh: GitHub, pr: int, sha: str, force: str) -> str | None:
    """Post the worker's review; return the reason when the run ended without one."""
    path = f"/pulls/{pr}"
    pull = gh.call("GET", path)
    if pull["head"]["sha"] != sha or pull["state"] != "open" or pull["draft"]:
        return None
    value = result("review", pr=str(pr), sha=sha, force=force)
    if value.get("status") == "no-review":
        # The reason is read from the pull request as it is when the run has ended.
        pull = gh.call("GET", path)
        reason, never = no_review_reason(pull)
        gh.call(
            "POST",
            f"{path}/reviews",
            {
                "commit_id": sha,
                "event": "COMMENT",
                "body": no_review_body(sha, reason, never),
            },
        )
        return reason
    payload = review_payload(value, sha)
    pull = gh.call("GET", path)
    if pull["head"]["sha"] != sha or pull["state"] != "open" or pull["draft"]:
        return None
    try:
        gh.call("POST", f"{path}/reviews", payload)
    except urllib.error.HTTPError as exc:
        if exc.code != 422 or not payload["comments"]:
            raise
        for comment in payload.pop("comments"):
            payload["body"] += (
                f"\n\n**{comment['path']}:{comment['line']}**\n\n{comment['body']}"
            )
        gh.call("POST", f"{path}/reviews", payload)
    return None


def ask_for_labels(messages: list[dict[str, str]], model: str, max_tokens: int) -> str:
    return _text_request(messages, model, max_tokens, review=False)


def ask_for_text(messages: list[dict[str, str]], model: str, max_tokens: int) -> str:
    """Use the worker's text-only label transport without agent tools."""
    return _text_request(messages, model, max_tokens, review=True)


def _text_request(
    messages: list[dict[str, str]], model: str, max_tokens: int, *, review: bool
) -> str:
    request: dict[str, Any] = {"messages": messages, "model": model, "max_tokens": max_tokens}
    if review:
        request["purpose"] = "fork_review"
    payload = json.dumps(request)
    if len(payload.encode()) > 50_000:
        raise ValueError("the text request exceeds the dispatch size limit")
    answer = result("label", prompt=payload).get("answer")
    if not isinstance(answer, str):
        raise TypeError("the text result did not contain model text")
    return answer


def weekly_result(value: dict[str, Any], sha: str) -> dict[str, Any]:
    if (
        value.get("schema") != 1
        or value.get("sha") != sha
        or value.get("suite") != "weekly"
    ):
        raise ValueError("real-agent result does not cover the requested weekly commit")
    rows = value.get("scenarios")
    if not isinstance(rows, list):
        raise TypeError("real-agent scenarios must be an array")
    required = set(load_policy()["weekly_agent_scenarios"])
    observed: set[str] = set()
    for row in rows:
        if not isinstance(row, dict) or row.get("id") not in required:
            raise ValueError("unrecognized real-agent scenario")
        scenario_id = row["id"]
        if scenario_id in observed:
            raise ValueError(f"duplicate real-agent result for {scenario_id}")
        if row.get("status") not in {"pass", "fail", "error"}:
            raise ValueError(f"invalid status for real-agent scenario {scenario_id}")
        observed.add(scenario_id)
    if missing := required - observed:
        raise ValueError(f"missing real-agent results: {', '.join(sorted(missing))}")
    return value


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("kind", choices=("review", "weekly"))
    options = parser.parse_args()
    if options.kind == "review":
        gh = GitHub(os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_TOKEN"])
        publish_review(
            gh, int(os.environ["PR"]), os.environ["HEAD_SHA"], os.environ["FORCE"]
        )
    else:
        sha = os.environ["TEAMUP_SHA"]
        try:
            value = weekly_result(result("weekly", sha=sha), sha)
        except Exception as error:  # noqa: BLE001 - keep private exceptions out of public logs
            timed_out = isinstance(error, WeeklyTimeout)
            reason = error.reason if timed_out else "collection_error"
            if output := os.environ.get("GITHUB_OUTPUT"):
                with Path(output).open("a", encoding="utf-8") as stream:
                    stream.write(f"agent_failure={reason}\n")
            raise SystemExit(str(error) if timed_out else "weekly collection failed") from None
        Path("agents.json").write_text(json.dumps(value), encoding="utf-8")


if __name__ == "__main__":
    main()
