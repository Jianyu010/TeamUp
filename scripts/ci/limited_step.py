"""Run the Linux nightly scenarios and account for their entire process tree."""

import argparse
import ctypes
import math
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from tests.scenarios import _results

PR_SET_CHILD_SUBREAPER = 36


def _adopt_orphans():
    # A Server or Client can start a new session. When its parent exits,
    # Linux reparents it to this wrapper, independent of process groups.
    signal.signal(signal.SIGCHLD, signal.SIG_DFL)
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "Could not supervise scenario processes")


def _wait_for_command(child, limit):
    """Reap adopted orphans promptly without extending the command's deadline."""
    deadline = time.monotonic() + limit
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            # Check the command itself once more, even during a flood of exits.
            return child.wait(timeout=0)
        pid, status = os.waitpid(-1, os.WNOHANG)
        if pid == child.pid:
            # We consumed Popen's wait status. Preserve its negative signal codes.
            child.returncode = os.waitstatus_to_exitcode(status)
            return child.returncode
        if not pid:
            time.sleep(min(0.05, remaining))


def _stop_children():
    """Reap each generation until the kernel says there are no children."""
    start = time.monotonic()
    children = Path("/proc/thread-self/children")
    while time.monotonic() - start < 20:
        try:
            pid, _ = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return True
        if pid:
            continue
        # Only this single-threaded supervisor reaps its children. A PID in
        # this snapshot cannot be reused before our next waitpid call.
        sig = signal.SIGTERM if time.monotonic() - start < 2 else signal.SIGKILL
        for child in children.read_text().split():
            try:
                os.kill(int(child), sig)
            except ProcessLookupError:
                pass
        time.sleep(0.05)
    return False


def _error(phase, detail, exc=None):
    # Never include exception text: it can contain paths or command arguments.
    if exc is not None and exc.errno is not None:
        detail += f" (errno {exc.errno})"
    # Keep the step ID for command outcomes, distinct from supervisor failures.
    key = {"signal": "step", "waiting": "wait"}.get(phase, phase)
    return _results.scenario_entry(f"scenarios-{key}", f"Scenarios (NS) {phase}", "error", 0, detail)


def run(command, limit, out):
    started = _results.utc_now()
    rows = []
    no_children_left = False
    cleanup_error = None
    code = 1
    output = os.environ.get("GITHUB_OUTPUT")
    env = os.environ.copy()
    env.pop("GITHUB_OUTPUT", None)
    try:
        _adopt_orphans()
        child = subprocess.Popen(command, env=env)
    except OSError as exc:
        rows.append(_error("start", "Linux scenarios could not start. Performance skipped.", exc))
    else:
        try:
            code = _wait_for_command(child, limit)
        except subprocess.TimeoutExpired:
            code = 124
            rows.append(
                _results.scenario_entry(
                    "scenarios-step",
                    "Scenarios (NS)",
                    "error",
                    limit,
                    f"Linux scenarios timed out at the {limit:g} second limit.",
                )
            )
        except OSError as exc:
            rows.append(_error("waiting", "Waiting for Linux scenarios failed.", exc))
        finally:
            try:
                no_children_left = _stop_children()
            except OSError as exc:
                cleanup_error = exc
        if not no_children_left:
            if code < 0:
                rows.append(_error("signal", f"Linux scenarios ended by signal {-code}."))
            rows.append(
                _error(
                    "cleanup",
                    "Performance skipped because the end of all Linux scenario processes could not be verified.",
                    cleanup_error,
                )
            )
            code = code or 1
    _results.write(out, _results.document("nightly", started, rows, []))
    if no_children_left and output:
        with open(output, "a", encoding="utf-8") as stream:
            print("no_children_left=true", file=stream)
    return code


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=float, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if (
        args.command[:1] != ["--"]
        or len(args.command) < 2
        or not 0 < args.limit < math.inf
    ):
        parser.error("Supply a positive time limit and -- COMMAND")
    if sys.platform != "linux":
        parser.error("Linux child process supervision is required")
    return run(args.command[1:], args.limit, args.out)


if __name__ == "__main__":
    raise SystemExit(main())
