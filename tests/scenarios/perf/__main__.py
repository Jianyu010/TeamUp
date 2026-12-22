import argparse
import asyncio
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import traceback
from contextlib import suppress
from pathlib import Path

from tests.scenarios import _results, _stack
from tests.scenarios.perf.benchmarks import BENCHMARKS, BenchmarkFailure

# One benchmark must never cost the whole run: each one runs in its own process
# under its own wall-clock limit. A benchmark that hangs or runs long turns only
# its own ID red. The default is a hang limit, not a speed requirement, so the
# IDs that legitimately need longer carry their measured reason here.
DEFAULT_LIMIT = 600
LIMITS = {
    # 656.9 s on Windows in the split run of 2026-12-22.
    "NP-17": 1200,
    # Weekly load points allow 300, 300 and 480 s each.
    "NP-19": 1800,
    # The benchmark enforces a 1200 s budget inside itself.
    "NP-21": 1800,
}
# Below this the remaining budget cannot start a benchmark at all.
MINIMUM_START = 60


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


def _kernel32():
    """The Windows API entry points this module uses, with their real types."""
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPWSTR]
    kernel32.SetInformationJobObject.restype = wintypes.BOOL
    kernel32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel32.TerminateJobObject.restype = wintypes.BOOL
    kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    return kernel32


def _windows_job():
    """A Job Object that dies with its handle, so no descendant is left behind."""
    try:
        import ctypes
        from ctypes import wintypes

        class Basic(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_int64),
                ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class IoCounters(ctypes.Structure):
            _fields_ = [
                ("ReadOperationCount", ctypes.c_uint64),
                ("WriteOperationCount", ctypes.c_uint64),
                ("OtherOperationCount", ctypes.c_uint64),
                ("ReadTransferCount", ctypes.c_uint64),
                ("WriteTransferCount", ctypes.c_uint64),
                ("OtherTransferCount", ctypes.c_uint64),
            ]

        class Extended(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", Basic),
                ("IoInfo", IoCounters),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        kernel32 = _kernel32()
        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            return None
        limits = Extended()
        limits.BasicLimitInformation.LimitFlags = 0x2000  # KILL_ON_JOB_CLOSE
        # JobObjectExtendedLimitInformation
        if not kernel32.SetInformationJobObject(
            job, 9, ctypes.byref(limits), ctypes.sizeof(limits)
        ):
            kernel32.CloseHandle(job)
            return None
        return job
    except (OSError, AttributeError, ValueError):
        return None


def _spawn(argv, handle):
    """Start a benchmark process so that everything it starts can be stopped."""
    if os.name != "nt":
        return subprocess.Popen(
            argv, stdout=handle, stderr=subprocess.STDOUT, start_new_session=True
        ), None
    job = _windows_job()
    proc = subprocess.Popen(argv, stdout=handle, stderr=subprocess.STDOUT)
    if job is not None:
        kernel32 = _kernel32()
        # PROCESS_SET_QUOTA | PROCESS_TERMINATE
        process = kernel32.OpenProcess(0x0100 | 0x0001, False, proc.pid)
        if process and kernel32.AssignProcessToJobObject(job, process):
            kernel32.CloseHandle(process)
        else:
            if process:
                kernel32.CloseHandle(process)
            kernel32.CloseHandle(job)
            job = None
    return proc, job


def _terminate(proc, job=None):
    """Stop a benchmark process and everything it started."""
    if job is not None:
        kernel32 = _kernel32()
        kernel32.TerminateJobObject(job, 1)
        kernel32.CloseHandle(job)
    elif os.name == "nt":
        # Without a Job Object a grandchild whose parent already exited survives.
        print(
            "::warning::no Job Object for the benchmark process; "
            "taskkill /T can leave a descendant behind",
            flush=True,
        )
        subprocess.run(
            ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
            capture_output=True,
            check=False,
        )
    else:
        with suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
    with suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=30)


def run_in_child(id_, suite, quick, workdir, limit, clipped=False):
    """Run one benchmark in its own process; return (status, detail, took, metrics)."""
    out = workdir / f"{id_}.json"
    log = workdir / f"{id_}.log"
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
    with log.open("wb") as handle:
        proc, job = _spawn(argv, handle)
    timed_out = False
    try:
        code = proc.wait(timeout=limit)
    except subprocess.TimeoutExpired:
        _terminate(proc, job)
        code, timed_out = None, True
    took = time.monotonic() - started

    metrics = []
    status = "error"
    detail = f"the benchmark process exited with status {code}"
    if out.exists():
        try:
            document = json.loads(out.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            detail = "the benchmark wrote no readable results"
        else:
            metrics = document.get("metrics") or []
            rows = document.get("scenarios") or []
            if rows:
                status = str(rows[0].get("status") or "error")
                detail = str(rows[0].get("detail") or "")
    if timed_out:
        reason = (
            f"stopped at the run's remaining budget ({limit:.0f}s)"
            if clipped
            else f"exceeded its {limit:.0f}s limit"
        )
        status = "error"
        detail = f"{reason} after {took:.0f}s with {len(metrics)} checkpointed metrics"
    if status != "pass":
        detail = f"{detail}\n{log.read_text(errors='replace')[-1500:]}".strip()
    return status, detail, took, metrics


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m tests.scenarios.perf")
    parser.add_argument("--out", type=Path)
    parser.add_argument("--suite", choices=("nightly", "weekly"), default="nightly")
    parser.add_argument("--quick", action="store_true", help="use small smoke fixtures")
    parser.add_argument("--only", help="comma-separated benchmark IDs")
    parser.add_argument(
        "--budget",
        type=float,
        help="stop starting benchmarks once this many seconds have been spent",
    )
    parser.add_argument("--child", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    out = args.out or _results.results_dir() / args.suite / "perf.json"
    benchmarks = benchmark_registry(args.suite)
    # One list holds NS and NP ids; drop or keep the ones this runner owns and
    # ignore the rest.
    excluded = _id_list("TEAMUP_SCENARIO_EXCLUDE")
    only = _id_list("TEAMUP_SCENARIO_ONLY")
    dropped = sorted(excluded & benchmarks.keys())
    if dropped:
        print(f"dropped by TEAMUP_SCENARIO_EXCLUDE: {', '.join(dropped)}", flush=True)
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
    if args.child:
        # The parent asked for exactly these IDs; run them in this process.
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
    else:
        workdir = Path(tempfile.mkdtemp(prefix="tu-perf-child-"))
        deadline = None if args.budget is None else time.monotonic() + args.budget
        try:
            for id_, (title, _) in selected.items():
                limit = LIMITS.get(id_, DEFAULT_LIMIT)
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
                        )
                        checkpoint()
                        print(f"{id_} error 0.0s  {title} (budget exhausted)", flush=True)
                        continue
                    clipped = remaining < limit
                    limit = min(limit, remaining)
                print(f"{id_} started  {title}", flush=True)
                status, detail, took, child_metrics = run_in_child(
                    id_, args.suite, args.quick, workdir, limit, clipped
                )
                metrics += child_metrics
                scenarios[id_] = _results.scenario_entry(
                    id_, title, status, took, detail[-1800:]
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
