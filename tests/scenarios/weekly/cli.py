"""Command line: run the WE-xx scenarios and write the schema-1 summary."""

import argparse
import asyncio
import http.client
import json
import math
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

from .agents import DEFAULT_BASE_URL, DEFAULT_MODEL, PROVIDER
from .run import Failure
from .scenarios import SCENARIOS, Scenario

SUITE_SECONDS = 80 * 60  # the contract allows 90 minutes in all
SUITE_TURNS = 120  # target for the whole suite is under 150 agent turns


def stamp(value: float) -> str:
    return datetime.fromtimestamp(value, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def stats(values: list[float]) -> dict:
    ordered = sorted(values)

    def pick(fraction):
        return ordered[max(0, math.ceil(fraction * len(ordered)) - 1)]

    return {
        "n": len(ordered),
        "p50": round(pick(0.5), 1),
        "p95": round(pick(0.95), 1),
        "p99": round(pick(0.99), 1),
        "mean": round(sum(ordered) / len(ordered), 1),
        "max": round(ordered[-1], 1),
    }


def metrics_for(scenario: Scenario, run) -> list[dict]:
    labels = {"scenario": scenario.id, "agents": scenario.agents}
    turns = run.turns

    def entry(name, unit, values, extra=None):
        return {
            "id": scenario.id,
            "name": name,
            "unit": unit,
            "labels": labels,
            "stats": stats(values),
            "extra": extra or {},
        }

    out = [
        entry("wall_time", "s", [run.elapsed]),
        entry("agent_turns", "count", [len(turns)]),
        entry("model_calls", "count", [sum(t.steps for t in turns)]),
        entry("teamup_tool_calls", "count", [sum(len(t.calls) for t in turns)]),
    ]
    latencies = [
        min(t.sent_times()) - t.started
        for t in turns
        if t.kind == "wake" and t.sent_times()
    ]
    if latencies:
        out.append(entry("wake_to_reply_latency", "s", latencies))
    total = sum(t.tokens["total"] for t in turns)
    if total:
        out.append(
            entry(
                "llm_tokens",
                "tokens",
                [total],
                {
                    "input": sum(t.tokens["input"] for t in turns),
                    "output": sum(t.tokens["output"] for t in turns),
                },
            )
        )
    return out


# The refusal text is published in the result rows and the weekly-failure issue. A
# relay may echo a credential in it: a prefixed key or a bearer token, in any letter
# case, or any unbroken run of 32 or more key characters. A dot is a key character:
# keys and tokens are often dotted, and a run cut at its dots would show the rest.
KEY = r"A-Za-z0-9_\-+/=."
KEY_SHAPED = re.compile(
    rf"(?<![A-Za-z0-9])(?i:sk|pk|rk|ghp|gho|ghs)[-_][{KEY}]{{6,}}"
    r"|\b(?i:Bearer)\s+\S+"
    rf"|[{KEY}]{{32,}}"
)
BEARER = re.compile(r"\b(?i:Bearer)\s+(\S+)")

# The relay's words on 2026-12-20, which do not have to repeat the model's name.
DENIAL = re.compile(
    r"not allowed to access model|can only access models", re.IGNORECASE
)

# What can join an id to a key. `=` is left out on the left so that `model=<id>`
# counts, and a dot joins only when a key character follows or precedes it, so that
# a sentence may end after the id.
GLUE = r"A-Za-z0-9_\-+/"
LEFT = rf"(?<![{GLUE}])(?<![{GLUE}]\.)"
RIGHT = rf"(?![{GLUE}=]|\.[{GLUE}=])"


def standalone(model: str) -> re.Pattern:
    """`model` in any letter case where it stands as a token of its own, alone or
    as opencode writes it, `csi-provider/<id>`. Glued to anything else that could be
    a key, it may be part of one."""
    return re.compile(
        rf"{LEFT}((?:{re.escape(PROVIDER)}/)?{re.escape(model)}){RIGHT}",
        re.IGNORECASE,
    )


def names(model: str) -> re.Pattern:
    """Whether a text names `model`: standalone, or behind one name-like path segment
    such as `csi-provider/<id>` or `models/<id>`.

    This only decides that a 400 or 404 is about the model. It spares nothing from
    redaction, so a wrong yes costs a refusal report whose text is still redacted.
    """
    return re.compile(
        rf"{LEFT}(?:[A-Za-z][A-Za-z0-9_.\-]{{0,31}}/)?{re.escape(model)}{RIGHT}",
        re.IGNORECASE,
    )


def redacted(text: str, *, keep: str) -> str:
    """`text` without key-shaped runs.

    Redaction comes first: a key is replaced whole even when it contains `keep`, the
    model id. The id is public and survives only where it stands as its own token.
    Behind any path prefix but the provider's own it is not spared, since the prefix
    could be part of a key.
    """
    if not keep:
        return KEY_SHAPED.sub("<redacted>", text)
    exactly = standalone(keep)
    # A bearer token goes whole, whatever delimiters it holds, unless it is the id.
    text = BEARER.sub(
        lambda found: found[0] if exactly.fullmatch(found[1]) else "<redacted>", text
    )
    # With one capturing group, the odd pieces are the standalone occurrences.
    return "".join(
        piece if index % 2 else KEY_SHAPED.sub("<redacted>", piece)
        for index, piece in enumerate(exactly.split(text))
    )


def relay_refusal(model: str, base_url: str) -> str | None:
    """Why the relay denies access to `model`, or None when it does not say so.

    Only an access denial counts: 401 or 403, or a 400 or 404 whose message names the
    model or uses the relay's own words for a key that may not use it. A rate limit, any other 4xx, a 5xx and an unreachable or broken relay are
    left to the scenarios, so this check cannot turn a working week red.
    """
    body = {
        "model": model,
        "max_tokens": 1,
        "messages": [{"role": "user", "content": "ping"}],
    }
    # The agents reach the relay directly, so an ambient proxy must not answer for it.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        request = urllib.request.Request(
            f"{base_url.rstrip('/')}/chat/completions",
            json.dumps(body).encode(),
            {"Content-Type": "application/json"},
        )
        with opener.open(request, timeout=60):
            return None
    except urllib.error.HTTPError as error:
        with error:
            if error.code not in (400, 401, 403, 404):
                return None
            try:
                text = error.read(4096).decode(errors="replace")
            except (OSError, http.client.HTTPException):
                return None
        try:
            reason = json.loads(text)["error"]["message"]
        except (ValueError, KeyError, TypeError):
            reason = text
        reason = " ".join(str(reason).split())
        named = names(model).search(reason) or DENIAL.search(reason)
        if error.code in (400, 404) and not named:
            return None
        return f"HTTP {error.code}: {redacted(reason, keep=model)[:400]}"
    except (OSError, ValueError, http.client.HTTPException):
        return None


async def run_one(scenario: Scenario, options: dict) -> dict:
    started = time.time()
    row = {"id": scenario.id, "title": scenario.title, "status": "pass", "detail": ""}
    if scenario.skip:
        row |= {"status": "skip", "detail": scenario.skip, "duration_s": 0.0}
        return row
    for old in Path(options["transcripts"]).glob(f"{scenario.id}-*.jsonl"):
        old.unlink()
    cap = scenario.max_turns
    options = options | {
        "max_turns": min(options["max_turns"], cap) if options["max_turns"] else cap,
        "max_seconds": options["max_seconds"] or scenario.max_seconds,
    }
    try:
        row["detail"] = await asyncio.wait_for(
            scenario.run(options), options["max_seconds"] + 120
        )
        if options["dry_run"]:
            row["detail"] += " (dry-run, scripted agents, no model calls)"
    except Failure as failure:
        row |= {"status": "fail", "detail": str(failure)}
    except Exception as error:  # noqa: BLE001 - report it as the scenario result
        row |= {"status": "error", "detail": f"{type(error).__name__}: {error}"}
    row["detail"] = row["detail"][:2000]
    row["duration_s"] = round(time.time() - started, 1)
    return row


async def suite(args) -> bool:
    results = Path(os.environ.get("TEAMUP_RESULTS_DIR", "results"))
    options = {
        "dry_run": args.dry_run,
        "max_turns": args.max_turns,
        "max_seconds": 180 if args.dry_run else 0,
        "model": os.environ.get("TEAMUP_AGENT_MODEL", DEFAULT_MODEL),
        "base_url": os.environ.get("TEAMUP_LLM_BASE_URL", DEFAULT_BASE_URL),
        "turn_timeout": 240,
        "settle": 1 if args.dry_run else 8,
        "transcripts": str(results / "weekly/transcripts"),
    }
    chosen = [s for s in SCENARIOS if not args.only or s.id in args.only]
    started = time.time()
    rows, metrics = [], []

    def write() -> None:
        summary = {
            "schema": 1,
            "suite": "weekly",
            "sha": os.environ.get("TEAMUP_SHA"),
            "version": os.environ.get("TEAMUP_VERSION"),
            "started_at": stamp(started),
            "finished_at": stamp(time.time()),
            "host": os.environ.get("TEAMUP_HOST") or socket.gethostname(),
            "scenarios": [
                *rows,
                *(
                    {
                        "id": scenario.id,
                        "title": scenario.title,
                        "status": "error",
                        "duration_s": 0.0,
                        "detail": "scenario did not finish",
                    }
                    for scenario in chosen[len(rows) :]
                ),
            ],
            "metrics": metrics,
        }
        args.out.parent.mkdir(parents=True, exist_ok=True)
        partial = args.out.with_suffix(".tmp")
        partial.write_text(json.dumps(summary, indent=2) + "\n")
        partial.replace(args.out)

    write()
    refusal = None
    if not args.dry_run and not all(scenario.skip for scenario in chosen):
        refusal = await asyncio.to_thread(
            relay_refusal, options["model"], options["base_url"]
        )
    if refusal:
        # No agent can take a turn, so every scenario would fail on its first judgment
        # with a detail that hides the cause. Report the cause once per scenario instead.
        detail = (
            f"model preflight: the relay refused model {options['model']!r} ({refusal})"
        )
        print(f"::error::{detail}", flush=True)
        for scenario in chosen:
            row = {"id": scenario.id, "title": scenario.title, "duration_s": 0.0}
            if scenario.skip:
                rows.append(row | {"status": "skip", "detail": scenario.skip})
            else:
                rows.append(row | {"status": "error", "detail": detail})
        write()
        return not any(row["status"] in ("fail", "error") for row in rows)
    try:
        await scenarios(chosen, options, rows, metrics, started, write)
    finally:
        write()
    return not any(row["status"] in ("fail", "error") for row in rows)


async def scenarios(chosen, options, rows, metrics, started, checkpoint) -> None:
    turns = 0
    for scenario in chosen:
        holder = options | {"collector": {}}
        if time.time() - started > SUITE_SECONDS or turns >= SUITE_TURNS:
            rows.append(
                {
                    "id": scenario.id,
                    "title": scenario.title,
                    "status": "error",
                    "duration_s": 0.0,
                    "detail": "suite time or turn budget exhausted before this scenario",
                }
            )
            checkpoint()
            continue
        row = await run_one(scenario, holder)
        rows.append(row)
        if run := holder["collector"].get(scenario.id):
            turns += len(run.turns)
            metrics += metrics_for(scenario, run)
        checkpoint()
        print(
            f"{row['id']} {row['status']:5} {row['duration_s']:7.1f}s  {row['detail'][:160]}",
            flush=True,
        )


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m tests.scenarios.weekly")
    parser.add_argument("--out", type=Path, default=Path("results/weekly/summary.json"))
    parser.add_argument(
        "--only", action="append", default=[], help="scenario ID, repeatable (WE-02)"
    )
    parser.add_argument(
        "--max-turns", type=int, default=0, help="override each scenario's turn cap"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="scripted agents instead of opencode; makes no model calls",
    )
    args = parser.parse_args(argv)
    args.only = [
        item.upper() for entry in args.only for item in entry.split(",") if item
    ]
    known = {scenario.id for scenario in SCENARIOS}
    if unknown := set(args.only) - known:
        parser.error(f"unknown scenario {sorted(unknown)}; known: {sorted(known)}")
    return 0 if asyncio.run(suite(args)) else 1


if __name__ == "__main__":
    sys.exit(main())
