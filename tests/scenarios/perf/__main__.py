import argparse
import asyncio
import json
import math
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import traceback
from contextlib import contextmanager, suppress
from pathlib import Path

from tests._env import minimal_env
from tests.scenarios import _results, _stack
from tests.scenarios.perf.benchmarks import (
    BENCHMARKS,
    BenchmarkFailure,
    ran_out_of_time,
    weekly_benchmarks,
)

# One benchmark must never cost the whole run: each one runs in its own process
# under its own wall-clock limit. A benchmark that hangs or runs long turns only
# its own ID red. The default is a hang limit, not a speed requirement, so the
# IDs that legitimately need longer carry their measured reason here. Windows gets
# longer limits through ``_stack.allow``.
DEFAULT_LIMIT = 600
LIMITS = {
    # 656.9 s on Windows in the split run of 2026-12-22.
    "NP-17": 1200,
    # Weekly load points allow 300, 300 and 480 s each.
    "NP-19": 1800,
    # The benchmark enforces a 1200 s budget inside itself.
    "NP-21": 1800,
    # Thirty changes, each with a Client restart, in 840 s inside itself.
    "NP-31": 1200,
    # The benchmark keeps a 300 s deadline; the rest covers setup and cleanup.
    "NP-34": 420,
}
# Below this the remaining budget cannot start a benchmark at all.
MINIMUM_START = 60
UNFINISHED = "benchmark did not finish"


def benchmark_limit(id_, suite):
    # A hang guard must cover the sum of internal deadlines plus setup.
    # It never decides performance. NP-28 starts a Server and Client for
    # each of three loads, each with 180 s nightly or 300 s weekly.
    if id_ == "NP-28":
        return _stack.allow(1200 if suite == "weekly" else 720)
    return _stack.allow(LIMITS.get(id_, DEFAULT_LIMIT))


def _id_list(name):
    return {
        value.strip() for value in os.environ.get(name, "").split(",") if value.strip()
    }


def benchmark_registry(profile):
    from tests.scenarios.perf.binding_swap import binding_swap
    from tests.scenarios.perf.codex_batching import CODEX_BATCH_BENCHMARKS
    from tests.scenarios.perf.connection_churn import connection_churn
    from tests.scenarios.perf.console_pressure import CONSOLE_BENCHMARKS
    from tests.scenarios.perf.desktop_offline import DESKTOP_OFFLINE_BENCHMARKS
    from tests.scenarios.perf.focused_rooms import FOCUSED_BENCHMARKS
    from tests.scenarios.perf.focused_session_churn import CHURN_BENCHMARKS
    from tests.scenarios.perf.hidden_room_histories import HISTORY_BENCHMARKS
    from tests.scenarios.perf.leadership_churn import LEADERSHIP_BENCHMARKS
    from tests.scenarios.perf.personal_server import PERSONAL_BENCHMARKS
    from tests.scenarios.perf.pressure import PRESSURE_BENCHMARKS
    from tests.scenarios.perf.private_room_pressure import PRIVATE_PRESSURE_BENCHMARKS
    from tests.scenarios.perf.profile_switching import profile_switching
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
            | PERSONAL_BENCHMARKS
            | PRIVATE_PRESSURE_BENCHMARKS
            | HISTORY_BENCHMARKS
            | weekly_benchmarks()
        )
        weekly["NP-27"] = (
            "Concurrent ping delivery across member handoffs",
            binding_swap,
        )
        weekly["NP-30"] = (
            "Rapid switching between desktop profiles",
            profile_switching,
        )
        weekly["NP-31"] = (
            "Interrupted connection changes in both directions",
            connection_churn,
        )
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


def child_env(home):
    keys = (
        "TEAMUP_SHA",
        "TEAMUP_HOST",
        "TEAMUP_VERSION",
        "TEAMUP_SCENARIO_TMPDIR",
        "TEAMUP_PRIVATE_PRESSURE_SEED",
        "TEAMUP_CONNECTION_CHURN_SEED",
        "TEAMUP_HIDDEN_HISTORY_SEED",
        "TEAMUP_WORKER_LOAD_SEED",
        "TEAMUP_CHROMIUM",
        "TEAMUP_REQUIRE_BROWSER",
        "PLAYWRIGHT_BROWSERS_PATH",
        "PYTHONUTF8",
    )
    extra = {key: os.environ[key] for key in keys if key in os.environ}
    # Keep the browser installation discoverable without sharing a user profile.
    if "PLAYWRIGHT_BROWSERS_PATH" not in extra:
        if sys.platform == "win32":
            cache = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData/Local"))
        elif sys.platform == "darwin":
            cache = Path.home() / "Library/Caches"
        else:
            cache = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))
        extra["PLAYWRIGHT_BROWSERS_PATH"] = str(cache / "ms-playwright")
    extra["PYTHONIOENCODING"] = "utf-8"
    extra["PYTHONUNBUFFERED"] = "1"
    return minimal_env(extra, home=home)


def _warn_images(images):
    if images:
        print(
            "::warning::Stopping benchmark processes: " + ", ".join(sorted(images)),
            flush=True,
        )


@contextmanager
def _spawn(argv, handle, env):
    if os.name == "nt":
        # Use the same suspended start and kill-on-close Job Object as integration.
        from tests.integration._windows_server import process_tree

        with process_tree(
            argv,
            stdout=handle,
            stderr=subprocess.STDOUT,
            env=env,
            report_images=_warn_images,
        ) as proc:
            yield proc
        return
    proc = subprocess.Popen(
        argv, stdout=handle, stderr=subprocess.STDOUT, env=env, start_new_session=True
    )
    try:
        yield proc
    finally:
        # The leader may already have exited while a grandchild is still running.
        with suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, 0)
            try:
                listing = subprocess.run(
                    ["ps", "-axo", "pgid=,comm="],
                    capture_output=True,
                    timeout=3,
                    env=env,
                    text=True,
                    errors="replace",
                    check=False,
                )
                _warn_images(
                    {
                        Path(line.split(None, 1)[1]).name
                        for line in listing.stdout.splitlines()
                        if len(line.split(None, 1)) == 2
                        and line.split(None, 1)[0] == str(proc.pid)
                    }
                )
            except (OSError, subprocess.TimeoutExpired):
                pass
            finally:
                os.killpg(proc.pid, signal.SIGKILL)
        proc.wait(timeout=5)


def _read_child(out, id_, suite, code):
    # Return the origin of the detail separately. A child cannot opt its
    # private output into the CI log by imitating a runner error.
    try:
        document = json.loads(out.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        # Only a timeout before the first checkpoint can excuse an absent file.
        if code is None and isinstance(exc, FileNotFoundError):
            return "error", UNFINISHED, [], True, _results.TOO_SLOW
        return "error", f"child exited {code} without a readable result", [], True, None
    if not isinstance(document, dict) or document.get("suite") != suite:
        return "error", "child reported the wrong suite", [], True, None
    rows = document.get("scenarios")
    if not isinstance(rows, list) or len(rows) != 1:
        return "error", "child must report exactly one scenario", [], True, None
    row = rows[0]
    if not isinstance(row, dict) or row.get("id") != id_:
        return "error", f"child reported the wrong ID for {id_}", [], True, None
    metrics = document.get("metrics")
    if not isinstance(metrics, list) or not all(
        isinstance(m, dict)
        and {"id", "name", "labels", "unit"} <= m.keys()
        and isinstance(m.get("stats"), dict)
        and {"n", "p50", "p95", "p99", "max"} <= m["stats"].keys()
        for m in metrics
    ):
        return "error", "child reported invalid metrics", [], True, None
    status = row.get("status")
    if status not in ("pass", "fail", "error"):
        return "error", "child reported an invalid status", [], True, None
    if status == "pass" and code not in (0, None):
        return (
            "error",
            f"child exited {code} after reporting a pass",
            metrics,
            True,
            None,
        )
    slow = status != "pass" and row.get("failure") == _results.TOO_SLOW
    failure = _results.TOO_SLOW if slow else None
    return status, str(row.get("detail") or ""), metrics, False, failure


def _print_lines(id_, text, byte_limit, line_limit):
    lines = text.splitlines()[-line_limit:]
    bounded = "\n".join(lines).encode("utf-8", "replace")[-byte_limit:]
    for line in bounded.decode("utf-8", "ignore").splitlines():
        print(f"{id_} | {line}", flush=True)


def _failure_log(id_, status, detail, log, *, runner_detail=False):
    # Only the runner can describe a private child's failure, except for
    # NP-29's sanitized seed line. Never expose these workspace logs.
    private = id_ in {"NP-22", "NP-23", "NP-24", "NP-25", "NP-26", "NP-29"}
    if runner_detail or not private:
        _print_lines(id_, detail, 2000, 24)
    elif id_ == "NP-29" and status == "fail" and detail.startswith("NP-29 seed="):
        _print_lines(id_, detail.splitlines()[0], 2000, 1)
    if private:
        return
    with log.open("rb") as stream:
        offset = max(0, log.stat().st_size - 16000)
        stream.seek(offset)
        tail = stream.read().decode("utf-8", errors="replace")
    _print_lines(id_, tail, 4000, 48)


def run_in_child(id_, suite, quick, workdir, limit, clipped=False):
    """Run one benchmark in its own process; return (status, detail, took, metrics, failure)."""
    out = workdir / f"{id_}.json"
    argv = [
        sys.executable,
        "-m",
        "tests.scenarios.perf",
        "--suite",
        suite,
        "--only",
        id_,
        "--out",
        str(out),
        "--child",
    ]
    if quick:
        argv.append("--quick")
    started = time.monotonic()
    timed_out = False
    env = child_env(workdir / f"{id_}-home")
    log = workdir / f"{id_}.log"
    with log.open("wb") as handle, _spawn(argv, handle, env) as proc:
        try:
            code = proc.wait(timeout=max(0, limit - (time.monotonic() - started)))
        except subprocess.TimeoutExpired:
            code, timed_out = None, True
    took = time.monotonic() - started
    status, detail, metrics, runner_detail, failure = _read_child(
        out, id_, suite, code
    )
    if timed_out:
        reason = (
            f"stopped at the run's remaining budget ({limit:.0f}s)"
            if clipped
            else f"exceeded its {limit:.0f}s limit"
        )
        # Validation errors and recorded failures survive a later timeout.
        placeholder = status == "error" and detail == UNFINISHED and not runner_detail
        failed = status != "pass" and not placeholder and failure != _results.TOO_SLOW
        runner_detail = True
        status, failure = "error", None if failed else _results.TOO_SLOW
        detail = f"{reason} after {took:.0f}s with {len(metrics)} checkpointed metrics"
        if failed:  # the child's own words may be private, so do not repeat them
            detail += ", having already reported another failure"
    # Keep the verdict separate from child logs, which may contain private data.
    if status != "pass":
        _failure_log(id_, status, detail, log, runner_detail=runner_detail)
    return status, detail, took, metrics, failure


def main(argv=None):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="backslashreplace")
    parser = argparse.ArgumentParser(prog="python -m tests.scenarios.perf")
    parser.add_argument("--out", type=Path)
    parser.add_argument("--suite", choices=("nightly", "weekly"), default="nightly")
    parser.add_argument("--quick", action="store_true", help="use small smoke fixtures")
    parser.add_argument("--only", help="comma-separated benchmark IDs")
    parser.add_argument(
        "--budget",
        type=float,
        help="cap the current child and all remaining benchmarks at this total time",
    )
    parser.add_argument("--child", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.budget is not None and (not math.isfinite(args.budget) or args.budget < 0):
        parser.error("--budget must be a finite non-negative number")
    out = args.out or _results.results_dir() / args.suite / "perf.json"
    benchmarks = benchmark_registry(args.suite)
    # One list holds NS and NP ids; drop or keep the ones this runner owns and
    # ignore the rest.
    if args.child and (not args.only or "," in args.only or not args.only.strip()):
        parser.error("a child requires exactly one --only ID")
    excluded = set() if args.child else _id_list("TEAMUP_SCENARIO_EXCLUDE")
    only = set() if args.child else _id_list("TEAMUP_SCENARIO_ONLY")
    if only and excluded:
        parser.error("TEAMUP_SCENARIO_ONLY and TEAMUP_SCENARIO_EXCLUDE conflict")
    dropped = sorted(excluded & benchmarks.keys())
    if dropped:
        print(f"dropped by TEAMUP_SCENARIO_EXCLUDE: {', '.join(dropped)}", flush=True)
    if only:
        wanted = only & benchmarks.keys()
        print(f"kept by TEAMUP_SCENARIO_ONLY: {', '.join(sorted(wanted))}", flush=True)
    else:
        wanted = (
            {x.strip() for x in args.only.split(",")} if args.only else set(benchmarks)
        )
        wanted -= excluded
    unknown = sorted(wanted - benchmarks.keys())
    if unknown:
        parser.error(f"unknown benchmark(s) for {args.suite}: {', '.join(unknown)}")

    started_at = _results.utc_now()
    selected = {key: pair for key, pair in benchmarks.items() if key in wanted}
    metrics = []
    scenarios = {
        key: _results.scenario_entry(key, title, "error", 0, UNFINISHED)
        for key, (title, _) in selected.items()
    }

    def checkpoint():
        doc = _results.document(
            args.suite, started_at, list(scenarios.values()), metrics
        )
        _results.write(out, doc)

    checkpoint()
    if args.child:
        # The parent asked for exactly these IDs; run them in this process.
        for id_, (title, runner) in selected.items():
            started = time.monotonic()
            problem = None
            try:
                metrics += asyncio.run(run_one(runner, args.quick, args.suite))
                status, detail = "pass", ""
            except BenchmarkFailure as error:
                problem = error
                metrics.extend(error.metrics)
                status, detail = "fail", str(error)
            except AssertionError as error:
                problem = error
                status, detail = "fail", traceback.format_exc()[-1800:]
                print(detail)
            except Exception as error:  # noqa: BLE001 - a failed benchmark is reported, not raised
                problem = error
                status, detail = "error", traceback.format_exc()[-1800:]
                print(detail)
            took = time.monotonic() - started
            slow = problem is not None and ran_out_of_time(problem)
            failure = _results.TOO_SLOW if slow else None
            scenarios[id_] = _results.scenario_entry(
                id_, title, status, took, detail, failure=failure
            )
            checkpoint()
            print(f"{id_} {status} {took:.1f}s  {title}", flush=True)
    else:
        workdir = Path(tempfile.mkdtemp(prefix="tu-perf-child-"))
        deadline = None if args.budget is None else time.monotonic() + args.budget
        try:
            for id_, (title, _) in selected.items():
                limit = benchmark_limit(id_, args.suite)
                clipped = False
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining < MINIMUM_START:
                        scenarios[id_] = _results.scenario_entry(
                            id_,
                            title,
                            "error",
                            0,
                            "the run's time budget was exhausted before this benchmark started",
                            failure=_results.TOO_SLOW,
                        )
                        checkpoint()
                        print(
                            f"{id_} error 0.0s  {title} (budget exhausted)", flush=True
                        )
                        continue
                    clipped = remaining < limit
                    limit = min(limit, remaining)
                print(f"{id_} started  {title}", flush=True)
                started = time.monotonic()
                try:
                    status, detail, took, child_metrics, failure = run_in_child(
                        id_, args.suite, args.quick, workdir, limit, clipped
                    )
                except (OSError, subprocess.SubprocessError) as error:
                    status, detail = (
                        "error",
                        f"child process failure: {type(error).__name__}",
                    )
                    took, child_metrics = time.monotonic() - started, []
                    failure = None
                metrics += child_metrics
                scenarios[id_] = _results.scenario_entry(
                    id_, title, status, took, detail[-1800:], failure=failure
                )
                checkpoint()
                print(f"{id_} {status} {took:.1f}s  {title}", flush=True)
        finally:
            shutil.rmtree(workdir, ignore_errors=True)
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
