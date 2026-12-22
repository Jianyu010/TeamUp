import argparse
import asyncio
import os
import sys
import time
import traceback
from pathlib import Path

from tests.scenarios import _results, _stack
from tests.scenarios.perf.benchmarks import BENCHMARKS, BenchmarkFailure


def _id_list(name):
    return {
        value.strip() for value in os.environ.get(name, "").split(",") if value.strip()
    }


def benchmark_registry(profile):
    from tests.scenarios.perf.binding_swap import binding_swap
    from tests.scenarios.perf.codex_batching import CODEX_BATCH_BENCHMARKS
    from tests.scenarios.perf.console_pressure import CONSOLE_BENCHMARKS
    from tests.scenarios.perf.desktop_offline import DESKTOP_OFFLINE_BENCHMARKS
    from tests.scenarios.perf.focused_rooms import FOCUSED_BENCHMARKS
    from tests.scenarios.perf.focused_session_churn import CHURN_BENCHMARKS
    from tests.scenarios.perf.leadership_churn import LEADERSHIP_BENCHMARKS
    from tests.scenarios.perf.pressure import PRESSURE_BENCHMARKS
    from tests.scenarios.perf.private_room_pressure import PRIVATE_PRESSURE_BENCHMARKS
    from tests.scenarios.perf.recovery import ARCHIVE_BENCHMARKS
    from tests.scenarios.perf.room_sync import ROOM_SYNC_BENCHMARKS
    from tests.scenarios.perf.session_pings import SESSION_PING_BENCHMARKS
    from tests.scenarios.perf.task_pressure import TASK_BENCHMARKS
    from tests.scenarios.perf.warm_room_views import (
        WARM_ROOM_BENCHMARKS,
        WARM_ROOM_RECOVERY,
    )

    scaled = (
        PRESSURE_BENCHMARKS
        | ARCHIVE_BENCHMARKS
        | CHURN_BENCHMARKS
        | TASK_BENCHMARKS
        | CONSOLE_BENCHMARKS
        | FOCUSED_BENCHMARKS
        | SESSION_PING_BENCHMARKS
        | LEADERSHIP_BENCHMARKS
        | WARM_ROOM_BENCHMARKS
        | CODEX_BATCH_BENCHMARKS
    )
    if profile == "weekly":
        weekly = (
            scaled
            | ROOM_SYNC_BENCHMARKS
            | DESKTOP_OFFLINE_BENCHMARKS
            | WARM_ROOM_RECOVERY
            | PRIVATE_PRESSURE_BENCHMARKS
        )
        weekly["NP-27"] = ("Concurrent ping delivery across member handoffs", binding_swap)
        return dict(sorted(weekly.items()))
    return BENCHMARKS | {
        key: value for key, value in sorted(scaled.items()) if key != "NP-10"
    }


async def run_one(runner, quick, profile):
    ws = _stack.Workspace(prefix="tu-perf-")
    try:
        return await runner(ws, quick, profile)
    except BaseException:
        print(ws.logs(1500))
        raise
    finally:
        ws.close()


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m tests.scenarios.perf")
    parser.add_argument("--out", type=Path)
    parser.add_argument("--suite", choices=("nightly", "weekly"), default="nightly")
    parser.add_argument("--quick", action="store_true", help="use small smoke fixtures")
    parser.add_argument("--only", help="comma-separated benchmark IDs")
    args = parser.parse_args(argv)
    out = args.out or _results.results_dir() / args.suite / "perf.json"
    benchmarks = benchmark_registry(args.suite)
    # One list holds NS and NP ids; drop or keep the ones this runner owns and
    # ignore the rest.
    excluded = _id_list("TEAMUP_SCENARIO_EXCLUDE")
    only = _id_list("TEAMUP_SCENARIO_ONLY")
    if excluded and sys.platform != "win32" and os.environ.get("CI"):
        parser.error(
            "TEAMUP_SCENARIO_EXCLUDE is a Windows-lane variable; only the Windows job may set it"
        )
    dropped = sorted(excluded & benchmarks.keys())
    if dropped:
        print(f"dropped by TEAMUP_SCENARIO_EXCLUDE: {', '.join(dropped)}", flush=True)
        path = os.environ.get("TEAMUP_SCENARIO_DROPPED_FILE")
        if path:
            target = Path(path)
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("a", encoding="utf-8") as handle:
                handle.writelines(f"{id_}\n" for id_ in dropped)
    if only:
        wanted = only & benchmarks.keys()
        print(f"kept by TEAMUP_SCENARIO_ONLY: {', '.join(sorted(wanted))}", flush=True)
    else:
        wanted = {x.strip() for x in args.only.split(",")} if args.only else set(benchmarks)
        wanted -= excluded
    unknown = sorted(wanted - benchmarks.keys())
    if unknown:
        parser.error(f"unknown benchmark(s) for {args.suite}: {', '.join(unknown)}")

    started_at = _results.utc_now()
    selected = {key: pair for key, pair in benchmarks.items() if key in wanted}
    metrics = []
    scenarios = {
        key: _results.scenario_entry(key, title, "error", 0, "benchmark did not finish")
        for key, (title, _) in selected.items()
    }

    def checkpoint():
        doc = _results.document(
            args.suite, started_at, list(scenarios.values()), metrics
        )
        _results.write(out, doc)

    checkpoint()
    for id_, (title, runner) in selected.items():
        started = time.monotonic()
        try:
            metrics += asyncio.run(run_one(runner, args.quick, args.suite))
            status, detail = "pass", ""
        except BenchmarkFailure as failure:
            metrics.extend(failure.metrics)
            status, detail = "fail", str(failure)
        except AssertionError:
            status, detail = "fail", traceback.format_exc()[-1800:]
            print(detail)
        except Exception:  # noqa: BLE001 - a failed benchmark is reported, not raised
            status, detail = "error", traceback.format_exc()[-1800:]
            print(detail)
        took = time.monotonic() - started
        scenarios[id_] = _results.scenario_entry(id_, title, status, took, detail)
        checkpoint()
        print(f"{id_} {status} {took:.1f}s  {title}", flush=True)
    for m in metrics:
        s = m["stats"]
        print(
            f"  {m['id']} {m['name']:<30} {m['labels']} {m['unit']}: "
            f"n={s['n']} p50={s['p50']} p95={s['p95']} p99={s['p99']} max={s['max']}"
        )
    print(f"wrote {out}")
    return 1 if any(s["status"] in {"error", "fail"} for s in scenarios.values()) else 0


if __name__ == "__main__":
    raise SystemExit(main())
