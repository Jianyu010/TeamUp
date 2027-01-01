"""Suite results (docs/ci/contract.md): merge, judge, and publish to the ``ci-data`` branch.

    python3 -m scripts.ci.results merge --suite nightly --out results/nightly/summary.json \
        results/nightly/scenarios.json results/nightly/perf.json
    python3 -m scripts.ci.results status results/nightly/summary.json   # exit 1 when red
    python3 -m scripts.ci.results publish --kind nightly results/nightly/summary.json
    python3 -m scripts.ci.results sync-site dashboards/site

``publish`` appends one JSON line to ``data/<kind>.jsonl``; ``sync-site`` copies the static
dashboards to the branch root. Both write one commit through the git data API (no git push: the
runners often cannot reach github.com) and retry when the branch moved. The branch is created as
an orphan on first use. GitHub Pages serves it. Standard library only.
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
from pathlib import Path
from typing import Any

from scripts.ci.gate import POLICY_PATH, GitHub, load_policy

BRANCH = "ci-data"
KINDS = ("nightly", "weekly", "repo", "releases", "ci")
RED = frozenset({"fail", "error"})
PLATFORMS = ("linux", "windows")
RAN = frozenset({"pass", "fail", "error"})
DETAIL_LIMIT = 2000


def _now() -> str:
    return dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _missing_title(suite: str, part: Path) -> str:
    if suite == "weekly" and part.name == "agents.json":
        title = {
            "queued_timeout": "private worker queued for 15 minutes without an observed start",
            "running_timeout": "private worker observed in progress but exceeded the collection deadline",
            "collection_error": "private worker collection failed",
        }.get(os.environ.get("TEAMUP_WEEKLY_AGENT_FAILURE", ""))
        if title:
            return title
    return f"{part.name} was not produced"


def platform_of(row: dict[str, Any]) -> str:
    """The platform a scenario or metric came from; a missing value means Linux."""
    return str(row.get("platform") or "linux")


def stamp_windows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Rows read from the Windows lane, marked Windows whatever the file says."""
    return [{**row, "platform": "windows"} for row in rows]


def baseline(row: dict[str, Any]) -> bool:
    """Whether a row is a Windows benchmark (``platform`` must already be stamped)."""
    return platform_of(row) == "windows" and str(row.get("id") or "").startswith("NP-")


def too_slow(row: dict[str, Any]) -> bool:
    """A Windows benchmark that only ran out of time: recorded, never red."""
    return (
        baseline(row) and row.get("status") in RED and row.get("failure") == "too_slow"
    )


def baseline_failures(summary: dict[str, Any]) -> list[dict[str, Any]]:
    """Windows benchmarks that ran out of time: warnings, not failures."""
    return [row for row in summary.get("scenarios") or [] if too_slow(row)]


def missing_baselines(
    windows: list[dict[str, Any]], metrics: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """An error entry when Windows benchmarks ran and none passed or recorded a number."""
    ran = [row for row in windows if baseline(row) and row.get("status") in RAN]
    if not ran or metrics or any(row.get("status") == "pass" for row in ran):
        return []
    return [
        windows_issue(
            "windows-baselines",
            "Windows performance baselines",
            "no Windows benchmark passed or recorded a metric",
        )
    ]


def windows_issue(id_: str, title: str, detail: str) -> dict[str, Any]:
    return {
        "id": id_,
        "title": title,
        "status": "error",
        "detail": detail[:DETAIL_LIMIT],
        "duration_s": 0,
        "platform": "windows",
    }


def scenario_id(target: str) -> bool:
    return (
        re.fullmatch(r"N[PS]-[0-9]{2}[A-Z]?(?:[.-][A-Za-z0-9]+)*", target) is not None
    )


def pytest_node(target: str) -> bool:
    path, _, name = target.partition("::")
    return path.startswith("tests/") and path.endswith(".py") and bool(name.strip())


def covered_by(reason: Any) -> list[str]:
    """The references a ``covered-by: <node>[, <node>...] (why)`` reason names; empty if none."""
    if not (isinstance(reason, str) and reason.startswith("covered-by:")):
        return []
    nodes: list[str] = []
    current: list[str] = []
    depth = 0
    for char in reason[len("covered-by:") :]:
        if depth == 0 and char == "(" and current and current[-1] == " ":
            break  # the "(why)" after the last node
        if depth == 0 and char == ",":
            nodes.append("".join(current))
            current = []
            continue
        depth += {"[": 1, "]": -1}.get(char, 0)
        current.append(char)
    nodes.append("".join(current))
    return [node.strip() for node in nodes]


def windows_coverage(
    linux: list[dict[str, Any]],
    windows: list[dict[str, Any]],
    exclusions: Any,
    metrics: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Error entries for Linux results that Windows does not match (docs/ci/contract.md).

    ``linux`` is the Linux base lane only. Every ID with a non-skip Linux result needs a
    non-skip Windows result unless ``exclusions`` (ID to reason, for this suite) lists it.
    An empty reason, or an ID Linux did not report, is an error. An excluded ID that passes
    on Windows prints a warning.
    """
    issues: list[dict[str, Any]] = []
    if not isinstance(exclusions, dict):
        issues.append(
            windows_issue(
                "windows-exclusions",
                "Windows exclusions",
                "windows_exclusions must be an object of ID to reason",
            )
        )
        exclusions = {}
    reported = {row.get("id") for row in linux}
    valid = {
        id_
        for id_, reason in exclusions.items()
        if isinstance(reason, str) and reason.strip()
    }
    bad = sorted(
        f"{id_} ({'no reason' if id_ not in valid else 'not reported by Linux'})"
        for id_ in exclusions
        if id_ not in valid or id_ not in reported
    )
    # A slow benchmark still exercised what it covers, if it recorded its own metrics.
    measured = {row.get("id") for row in metrics or []}
    covers = {
        row.get("id")
        for row in windows
        if row.get("status") == "pass" or too_slow(row) and row.get("id") in measured
    }
    for id_ in sorted(valid):
        reason = exclusions[id_]
        if not id_.startswith(("NP-", "NS-")) or not reason.startswith("covered-by:"):
            continue
        for target in covered_by(reason):
            if pytest_node(target):
                # Pytest nodes are checked in the pull request gate.
                continue
            if (
                not scenario_id(target)
                or target not in reported
                or target not in covers
                or target in exclusions
            ):
                bad.append(f"{id_} (invalid Windows cover: {target or 'missing ID'})")
    if bad:
        issues.append(
            windows_issue(
                "windows-exclusions",
                "Windows exclusions",
                "invalid windows_exclusions: " + ", ".join(bad),
            )
        )
    ran = {row.get("id") for row in linux if row.get("status") in RAN}
    done = {row.get("id") for row in windows if row.get("status") in RAN}
    uncovered = sorted(str(id_) for id_ in ran - done - valid)
    if uncovered:
        issues.append(
            windows_issue(
                "windows-coverage",
                "Windows coverage",
                "Windows result missing or skipped: " + ", ".join(uncovered),
            )
        )
    for row in windows:
        if row.get("id") in valid and row.get("status") == "pass":
            print(
                f"::warning::{row['id']} passes on Windows; "
                "remove it from windows_exclusions"
            )
    return issues


def windows_exclusions(suite: str, policy: Path = POLICY_PATH) -> Any:
    """The suite's ``windows_exclusions`` from the policy file; empty when it lists none."""
    listed = load_policy(policy).get("windows_exclusions", {})
    return listed.get(suite, {}) if isinstance(listed, dict) else listed


def add_browser_failure(summary: dict[str, Any]) -> None:
    """Judge setup once after platform coverage, before the issue's eight-error cut."""
    lanes = {"LINUX": "Linux", "WINDOWS": "Windows"}
    if summary["suite"] == "nightly":
        lanes.update(WINDOWS_PERF="Windows performance", LINUX_UPDATES="Linux updates")
    failed = [
        label
        for key, label in lanes.items()
        if os.environ.get(f"TEAMUP_CHROMIUM_{key}") == "failure"
    ]
    if failed:
        summary["scenarios"].insert(
            0,
            {
                "id": "chromium-setup",
                "title": "Chromium preparation failed on " + ", ".join(failed),
                "status": "error",
                "duration_s": 0,
                "detail": "The Chromium install step failed or timed out. Check its log.",
            },
        )


def merge(
    suite: str,
    parts: list[Path],
    *,
    windows_part: Path | None = None,
    windows_conclusion: str = "success",
    exclusions: Any = None,
) -> dict[str, Any]:
    """One schema-1 summary from the suite's part files; a missing part is an ``error`` entry.

    ``windows_part`` turns the Windows lane on for ``perf.json`` (never ``agents.json``).
    """
    summary: dict[str, Any] = {
        "schema": 1,
        "suite": suite,
        "sha": os.environ.get("TEAMUP_SHA") or None,
        "version": os.environ.get("TEAMUP_VERSION") or None,
        "started_at": None,
        "finished_at": None,
        "host": os.environ.get("TEAMUP_HOST") or None,
        "scenarios": [],
        "metrics": [],
    }
    for part in parts:
        if not part.exists():
            summary["scenarios"].append(
                {
                    "id": part.stem,
                    "title": _missing_title(suite, part),
                    "status": "error",
                    "duration_s": 0,
                    "detail": "the step that writes it crashed or timed out",
                }
            )
            continue
        data = json.loads(part.read_text(encoding="utf-8"))
        # The lane decides the platform. Only ``windows_part`` is Windows here, so a row
        # in another file cannot claim to be a Windows benchmark.
        for key in ("scenarios", "metrics"):
            summary[key] += [
                {name: value for name, value in row.items() if name != "platform"}
                for row in data.get(key) or []
            ]
        for key, pick in (("started_at", min), ("finished_at", max)):
            values = [v for v in (summary[key], data.get(key)) if v]
            summary[key] = pick(values) if values else None
        for key in ("sha", "version", "host"):
            summary[key] = summary[key] or data.get(key)
    if windows_part is not None:
        _merge_windows(
            summary, parts, windows_part, windows_conclusion, exclusions or {}
        )
    if suite == "weekly":
        add_browser_failure(summary)
    summary["finished_at"] = summary["finished_at"] or _now()
    return summary


def _merge_windows(
    summary: dict[str, Any],
    parts: list[Path],
    windows_part: Path,
    conclusion: str,
    exclusions: Any,
) -> None:
    def issue(detail: str) -> None:
        summary["scenarios"].append(
            windows_issue("windows-perf", "Windows performance evidence", detail)
        )

    if conclusion != "success":
        issue(f"required Windows job concluded {conclusion or 'without a verdict'}")
    try:
        data = json.loads(windows_part.read_text(encoding="utf-8"))
        scenarios, metrics = data.get("scenarios") or [], data.get("metrics") or []
        if not all(
            isinstance(rows, list) and all(isinstance(row, dict) for row in rows)
            for rows in (scenarios, metrics)
        ):
            raise ValueError("rows must be lists of objects")
    except (OSError, ValueError, AttributeError):
        issue(f"Windows {windows_part.name} was not produced or is unreadable")
        return
    if data.get("suite") != summary["suite"]:
        issue(f"Windows results must belong to the {summary['suite']} suite")
        return
    if summary["sha"] and data.get("sha") != summary["sha"]:
        issue("Windows results must belong to the same commit")
        return
    scenarios = stamp_windows(scenarios)
    summary["scenarios"] += scenarios
    summary["metrics"] += stamp_windows(metrics)
    summary["scenarios"] += missing_baselines(scenarios, metrics)
    linux = next((p for p in parts if p.name == "perf.json" and p.exists()), None)
    if linux is not None:
        base = json.loads(linux.read_text(encoding="utf-8")).get("scenarios") or []
        summary["scenarios"] += windows_coverage(
            base, scenarios, exclusions, metrics
        )


def red(summary: dict[str, Any]) -> list[dict[str, Any]]:
    """The failed scenarios; a summary with no scenario at all counts as red.

    A Windows benchmark that only ran out of time is a baseline (docs/ci/contract.md).
    """
    scenarios = summary.get("scenarios") or []
    if not scenarios:
        return [
            {"id": "-", "title": "no scenario ran", "status": "error", "detail": ""}
        ]
    return [s for s in scenarios if s.get("status") in RED and not too_slow(s)]


def _table_detail(row: dict[str, Any]) -> str:
    detail = str(row.get("detail") or "")
    if row.get("status") in RED:
        # Pytest groups the reason and its notes under consecutive E markers.
        # A later block supersedes any exception handled earlier in the case.
        reason = last_line = ""
        in_block = False
        for line in detail.splitlines():
            if line.strip():
                last_line = line.strip()
            marker = re.match(r"^E\s+", line)
            if marker and not in_block:
                reason = line[marker.end():].strip()
            in_block = bool(marker)
        detail = reason or last_line
    return " ".join(detail.splitlines()).replace("|", "\\|")[:160]


def markdown(summary: dict[str, Any]) -> str:
    """A short table for the job summary and failure issues."""
    lines = [
        (
            f"### {summary.get('suite')} · `{str(summary.get('sha') or '')[:7]}` · "
            f"{summary.get('version') or ''}"
        ),
        "",
        "| Scenario | Status | Time | Detail |",
        "| --- | --- | --- | --- |",
    ]
    for s in summary.get("scenarios") or []:
        detail = _table_detail(s)
        windows = " (Windows)" if platform_of(s) == "windows" else ""
        recorded = " (too slow, recorded only)" if too_slow(s) else ""
        lines.append(
            f"| {s.get('id')}{windows} {s.get('title') or ''} | {s.get('status')}{recorded} | "
            f"{s.get('duration_s', '')} s | {detail} |"
        )
    metrics = summary.get("metrics") or []
    if metrics:
        lines += [
            "",
            f"{len(metrics)} metric series recorded; see the performance dashboard.",
        ]
    return "\n".join(lines) + "\n"


class DataBranch:
    """Commits to the ``ci-data`` branch through the git data API."""

    def __init__(self, gh: GitHub, branch: str = BRANCH) -> None:
        self.gh = gh
        self.branch = branch

    def head(self) -> str | None:
        try:
            ref = self.gh.call("GET", f"/git/ref/heads/{self.branch}")
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None
            raise
        return str(ref["object"]["sha"])

    def read(self, path: str, commit: str | None) -> bytes:
        """A file's bytes at ``commit`` (empty when absent)."""
        if commit is None:
            return b""
        quoted = urllib.parse.quote(path)
        try:
            data = self.gh.call("GET", f"/contents/{quoted}?ref={commit}")
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return b""
            raise
        if data.get("content") and data.get("encoding") == "base64":
            return base64.b64decode(data["content"])
        blob = self.gh.call(
            "GET", f"/git/blobs/{data['sha']}"
        )  # over 1 MB: content is empty
        return base64.b64decode(blob["content"])

    def commit(self, change: Any, message: str, attempts: int = 5) -> str | None:
        """Apply ``change(read, head) -> {path: bytes}`` as one commit; None when nothing changed."""
        for attempt in range(attempts):
            head = self.head()
            files: dict[str, bytes] = change(lambda p, h=head: self.read(p, h), head)
            if head is not None and all(
                self.read(p, head) == b for p, b in files.items()
            ):
                print(f"results: {self.branch} already up to date")
                return None
            tree = [
                {
                    "path": path,
                    "mode": "100644",
                    "type": "blob",
                    "sha": self.gh.call(
                        "POST",
                        "/git/blobs",
                        {
                            "content": base64.b64encode(data).decode(),
                            "encoding": "base64",
                        },
                    )["sha"],
                }
                for path, data in sorted(files.items())
            ]
            base_tree = (
                self.gh.call("GET", f"/git/commits/{head}")["tree"]["sha"]
                if head
                else None
            )
            body: dict[str, Any] = {"tree": tree}
            if base_tree:
                body["base_tree"] = base_tree
            new_tree = self.gh.call("POST", "/git/trees", body)["sha"]
            commit = self.gh.call(
                "POST",
                "/git/commits",
                {
                    "message": message,
                    "tree": new_tree,
                    "parents": [head] if head else [],
                },
            )["sha"]
            try:
                if head is None:
                    self.gh.call(
                        "POST",
                        "/git/refs",
                        {"ref": f"refs/heads/{self.branch}", "sha": commit},
                    )
                else:
                    self.gh.call(
                        "PATCH",
                        f"/git/refs/heads/{self.branch}",
                        {"sha": commit, "force": False},
                    )
                print(f"results: {self.branch} → {commit[:7]} ({message})")
                return commit
            except urllib.error.HTTPError as exc:
                if exc.code not in (409, 422) or attempt == attempts - 1:
                    raise
                print(f"results: {self.branch} moved; retrying ({exc.code})")
                time.sleep(2 + attempt * 2)
        return None


def publish(branch: DataBranch, kind: str, record: dict[str, Any]) -> str | None:
    """Append ``record`` as one line of ``data/<kind>.jsonl``."""
    path = f"data/{kind}.jsonl"
    line = (
        json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
    ).encode()

    def change(read: Any, _head: str | None) -> dict[str, bytes]:
        current = read(path)
        if current and not current.endswith(b"\n"):
            current += b"\n"
        return {path: current + line}

    label = record.get("sha") or record.get("date") or record.get("tag") or ""
    return branch.commit(change, f"data: {kind} {str(label)[:10]}")


def sync_site(branch: DataBranch, site: Path) -> str | None:
    """Copy every file under ``site`` (sample data excepted) to the branch root."""
    files = {
        str(p.relative_to(site)): p.read_bytes()
        for p in sorted(site.rglob("*"))
        if p.is_file() and "sample-data" not in p.parts and p.name != "preview.sh"
    }
    files[".nojekyll"] = b""
    return branch.commit(lambda _read, _head: files, "site: sync dashboards from main")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="results", description=__doc__.splitlines()[0]
    )
    sub = parser.add_subparsers(dest="command", required=True)
    m = sub.add_parser("merge")
    m.add_argument("--suite", required=True)
    m.add_argument("--out", type=Path, required=True)
    m.add_argument("--windows-perf", type=Path)
    m.add_argument("--windows-conclusion")
    m.add_argument("--policy", type=Path, default=POLICY_PATH)
    m.add_argument("parts", type=Path, nargs="+")
    s = sub.add_parser("status")
    s.add_argument("summary", type=Path)
    p = sub.add_parser("publish")
    p.add_argument("--kind", choices=KINDS, required=True)
    p.add_argument("file", type=Path)
    y = sub.add_parser("sync-site")
    y.add_argument("site", type=Path)
    args = parser.parse_args(argv)

    if args.command == "merge":
        windows: dict[str, Any] = {}
        if args.windows_perf or args.windows_conclusion is not None:
            if not (args.windows_perf and args.windows_conclusion is not None):
                parser.error("--windows-perf and --windows-conclusion go together")
            windows = {
                "windows_part": args.windows_perf,
                "windows_conclusion": args.windows_conclusion,
                "exclusions": windows_exclusions(args.suite, args.policy),
            }
        summary = merge(args.suite, args.parts, **windows)
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(summary, indent=2) + "\n")
        print(
            f"results: {len(summary['scenarios'])} scenario(s), {len(summary['metrics'])} metric(s)"
        )
        return 0
    if args.command == "status":
        summary = json.loads(args.summary.read_text())
        text = markdown(summary)
        if os.environ.get("GITHUB_STEP_SUMMARY"):
            with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as fh:
                fh.write(text)
        for item in baseline_failures(summary):
            print(
                f"::warning::{item.get('id')} (Windows) {item.get('title')}: "
                f"too slow, recorded only"
            )
        failed = red(summary)
        for item in failed:
            windows = " (Windows)" if platform_of(item) == "windows" else ""
            print(
                f"::error::{item.get('id')}{windows} {item.get('title')}: "
                f"{item.get('status')}"
            )
        return 1 if failed else 0
    gh = GitHub(os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_TOKEN"])
    branch = DataBranch(gh)
    if args.command == "publish":
        publish(branch, args.kind, json.loads(args.file.read_text()))
    else:
        sync_site(branch, args.site)
    return 0


if __name__ == "__main__":
    sys.exit(main())
