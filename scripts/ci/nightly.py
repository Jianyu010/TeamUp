"""Merge and validate Nightly evidence before publishing or deciding a release."""

import argparse
import json
import math
from datetime import UTC, datetime
from pathlib import Path

BASE = ("base", "nightly/summary.json", "nightly", frozenset())
DEPLOYMENT = (
    (
        "macos",
        "nightly_macos/scenarios.json",
        "nightly_macos",
        frozenset({"NS-31A", "NS-31B"}),
    ),
    (
        "linux-updates",
        "nightly_linux_updates/scenarios.json",
        "nightly_linux_updates",
        frozenset({"NS-32"}),
    ),
)
STATS = ("p50", "p95", "p99", "mean", "max")
METADATA = ("host", "version", "started_at", "finished_at")


def _issue(lane, detail, status="error"):
    return {
        "id": lane,
        "title": "Nightly deployment rollout"
        if status == "skip"
        else "Nightly lane evidence",
        "status": status,
        "detail": detail,
        "duration_s": 0,
    }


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
        and row.get("status") in ("pass", "fail", "error", "skip")
        and isinstance(row.get("detail"), str)
        and len(row["detail"]) <= 2000
        and type(row.get("duration_s")) in (int, float)
        and row["duration_s"] >= 0
    )


def _valid_metric(row):
    if not isinstance(row, dict) or not all(
        isinstance(row.get(key), str) and row[key].strip()
        for key in ("id", "name", "unit")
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


def _part(path, suite, sha):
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
    return data


def judge(incoming, *, expected_sha, deployment_enabled, conclusions):
    """Collect independent lane results and fail closed when required evidence is absent."""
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
    for lane, path, suite, required in (
        BASE,
        *(DEPLOYMENT if deployment_enabled else ()),
    ):
        conclusion = conclusions.get(lane)
        if conclusion != "success":
            summary["scenarios"].append(
                _issue(
                    lane, f"required job concluded {conclusion or 'without a verdict'}"
                )
            )
        try:
            data = _part(incoming / path, suite, expected_sha)
        except (ValueError, OSError) as error:
            reason = (
                str(error)
                if type(error) is ValueError
                else "unreadable or missing artifact"
            )
            summary["scenarios"].append(_issue(lane, f"{path}: {reason}"))
            continue

        statuses = {row["id"]: row["status"] for row in data["scenarios"]}
        if len(statuses) != len(data["scenarios"]) or seen.intersection(statuses):
            summary["scenarios"].append(_issue(lane, "duplicate scenario IDs"))
        seen.update(statuses)
        missing = sorted(id_ for id_ in required if statuses.get(id_) in (None, "skip"))
        if missing:
            summary["scenarios"].append(
                _issue(
                    lane, "required scenarios missing or skipped: " + ", ".join(missing)
                )
            )
        summary["scenarios"].extend(data["scenarios"])
        summary["metrics"].extend(data["metrics"])
        for key in ("host", "version"):
            summary[key] = summary[key] or data.get(key)
        for key, pick in (("started_at", min), ("finished_at", max)):
            values = [
                value
                for value in (summary[key], data.get(key))
                if isinstance(value, str)
            ]
            summary[key] = pick(values) if values else None

    if not deployment_enabled:
        summary["scenarios"].append(
            _issue("deployment-e2e", "deployment lanes are awaiting rollout", "skip")
        )
    summary["finished_at"] = summary["finished_at"] or datetime.now(UTC).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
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
    parser.add_argument("--macos", required=True)
    parser.add_argument("--linux-updates", required=True)
    args = parser.parse_args()
    summary = judge(
        args.incoming,
        expected_sha=args.sha,
        deployment_enabled=args.deployment_enabled == "true",
        conclusions={
            "base": args.base,
            "macos": args.macos,
            "linux-updates": args.linux_updates,
        },
    )
    args.out.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
