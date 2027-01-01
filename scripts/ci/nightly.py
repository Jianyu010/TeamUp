"""Merge and validate Nightly evidence before publishing or deciding a release."""

import argparse
import json
import math
from datetime import UTC, datetime
from pathlib import Path

from scripts.ci import results
from scripts.ci.gate import POLICY_PATH

BASE = ("base", "nightly/summary.json", "nightly", frozenset())
DEPLOYMENT = (
    (
        "linux-updates",
        "nightly_linux_updates/scenarios.json",
        "nightly_linux_updates",
        frozenset({"NS-32"}),
    ),
)
WINDOWS = ("windows", "nightly_windows/summary.json", "nightly_windows", frozenset())
STATS = ("p50", "p95", "p99", "mean", "max")
METADATA = ("host", "version", "started_at", "finished_at")


def _issue(lane, detail, status="error", platform="linux"):
    issue = {
        "id": lane,
        "title": "Nightly deployment rollout"
        if status == "skip"
        else "Nightly lane evidence",
        "status": status,
        "detail": detail,
        "duration_s": 0,
    }
    return issue | {"platform": platform} if platform == "windows" else issue


def _finite_float(raw):
    value = float(raw)
    if not math.isfinite(value):
        raise ValueError("results contain a non-finite number")
    return value


def _valid_scenario(row):
    return (
        isinstance(row, dict)
        and all(
            isinstance(row.get(key), str) and row[key].strip()
            for key in ("id", "title")
        )
        and row.get("platform", "linux") in results.PLATFORMS
        and row.get("status") in ("pass", "fail", "error", "skip")
        and isinstance(row.get("detail"), str)
        and len(row["detail"]) <= 2000
        and type(row.get("duration_s")) in (int, float)
        and row["duration_s"] >= 0
    )


def _valid_metric(row):
    if (
        not isinstance(row, dict)
        or row.get("platform", "linux") not in results.PLATFORMS
        or not all(
            isinstance(row.get(key), str) and row[key].strip()
            for key in ("id", "name", "unit")
        )
    ):
        return False
    stats = row.get("stats")
    labels = row.get("labels")
    if (
        not isinstance(labels, dict)
        or not isinstance(row.get("extra"), dict)
        or not isinstance(stats, dict)
        or set(stats) != {"n", *STATS}
        or type(stats["n"]) is not int
        or stats["n"] < 0
    ):
        return False
    stat_types = (int, float) if stats["n"] else (type(None),)
    return all(type(stats[key]) in stat_types for key in STATS) and all(
        value is None or type(value) in (str, int, float, bool)
        for value in labels.values()
    )


def _part(path, suite, sha, platform="linux"):
    data = json.loads(
        path.read_text(encoding="utf-8"),
        parse_float=_finite_float,
        parse_constant=_finite_float,
    )
    if (
        not isinstance(data, dict)
        or type(data.get("schema")) is not int
        or (data["schema"], data.get("suite"), data.get("sha")) != (1, suite, sha)
    ):
        raise ValueError("wrong results schema, lane, or tested commit")
    if any(
        key not in data or data[key] is not None and not isinstance(data[key], str)
        for key in METADATA
    ):
        raise ValueError("invalid results metadata")
    scenarios = data.get("scenarios")
    metrics = data.get("metrics")
    if (
        not isinstance(scenarios, list)
        or not scenarios
        or not isinstance(metrics, list)
    ):
        raise ValueError("no scenario evidence or invalid metrics")
    if not all(_valid_scenario(row) for row in scenarios):
        raise ValueError("invalid scenario entry")
    if not all(_valid_metric(row) for row in metrics):
        raise ValueError("invalid metric entry")
    if any(row.get("platform", platform) != platform for row in (*scenarios, *metrics)):
        raise ValueError(f"rows claim a platform other than {platform}")
    return data


def judge(
    incoming,
    *,
    expected_sha,
    deployment_enabled,
    conclusions,
    windows_enabled=False,
    windows_exclusions=None,
):
    """Collect independent lane results and fail closed when required evidence is absent.

    With ``windows_enabled`` the Windows lane is read, stamped Windows, and must cover the
    Linux base lane (never the deployment lanes) except for ``windows_exclusions``.
    """
    summary = {
        "schema": 1,
        "suite": "nightly",
        "sha": expected_sha,
        "version": None,
        "host": None,
        "started_at": None,
        "finished_at": None,
        "scenarios": [],
        "metrics": [],
    }
    seen = set()
    base_rows = windows_rows = None
    windows_metrics = []
    for lane, path, suite, required in (
        BASE,
        *(DEPLOYMENT if deployment_enabled else ()),
        *((WINDOWS,) if windows_enabled else ()),
    ):
        platform = "windows" if lane == "windows" else "linux"
        name = "Windows " if platform == "windows" else ""
        conclusion = conclusions.get(lane)
        if conclusion != "success":
            summary["scenarios"].append(
                _issue(
                    lane,
                    f"required {name}job concluded {conclusion or 'without a verdict'}",
                    platform=platform,
                )
            )
        try:
            data = _part(incoming / path, suite, expected_sha, platform)
        except (ValueError, OSError) as error:
            reason = (
                str(error)
                if type(error) is ValueError
                else "unreadable or missing artifact"
            )
            summary["scenarios"].append(
                _issue(lane, f"{name}{path}: {reason}", platform=platform)
            )
            continue
        if platform == "windows":
            data = data | {
                key: results.stamp_windows(data[key])
                for key in ("scenarios", "metrics")
            }
            windows_rows = data["scenarios"]
            windows_metrics = data["metrics"]
        elif lane == "base":
            base_rows = data["scenarios"]

        statuses = {row["id"]: row["status"] for row in data["scenarios"]}
        keys = {(platform, id_) for id_ in statuses}
        if len(statuses) != len(data["scenarios"]) or seen.intersection(keys):
            summary["scenarios"].append(
                _issue(lane, f"duplicate {name}scenario IDs", platform=platform)
            )
        seen.update(keys)
        missing = sorted(id_ for id_ in required if statuses.get(id_) in (None, "skip"))
        if missing:
            summary["scenarios"].append(
                _issue(
                    lane, "required scenarios missing or skipped: " + ", ".join(missing)
                )
            )
        summary["scenarios"].extend(data["scenarios"])
        summary["metrics"].extend(data["metrics"])
        if platform == "windows":
            summary["scenarios"].extend(
                results.missing_baselines(data["scenarios"], data["metrics"])
            )
        for key in ("host", "version"):
            summary[key] = summary[key] or data.get(key)
        for key, pick in (("started_at", min), ("finished_at", max)):
            values = [
                value
                for value in (summary[key], data.get(key))
                if isinstance(value, str)
            ]
            summary[key] = pick(values) if values else None

    if base_rows is not None and windows_rows is not None:
        summary["scenarios"].extend(
            results.windows_coverage(
                base_rows, windows_rows, windows_exclusions or {}, windows_metrics
            )
        )
    summary["scenarios"].append(
        _issue("macos", "macOS deployment tests are manual", "skip")
    )
    if not deployment_enabled:
        summary["scenarios"].append(
            _issue(
                "deployment-e2e", "Linux Server deployment is awaiting rollout", "skip"
            )
        )
    summary["finished_at"] = summary["finished_at"] or datetime.now(UTC).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    results.add_browser_failure(summary)
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--incoming", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--sha", required=True)
    parser.add_argument(
        "--deployment-enabled", choices=("true", "false"), required=True
    )
    parser.add_argument("--base", required=True)
    parser.add_argument("--linux-updates", required=True)
    parser.add_argument("--windows-enabled", choices=("true", "false"), default="false")
    parser.add_argument("--windows", default="")
    parser.add_argument("--policy", type=Path, default=POLICY_PATH)
    args = parser.parse_args()
    windows = args.windows_enabled == "true"
    summary = judge(
        args.incoming,
        expected_sha=args.sha,
        deployment_enabled=args.deployment_enabled == "true",
        conclusions={
            "base": args.base,
            "linux-updates": args.linux_updates,
            "windows": args.windows,
        },
        windows_enabled=windows,
        windows_exclusions=results.windows_exclusions("nightly", args.policy)
        if windows
        else None,
    )
    args.out.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
