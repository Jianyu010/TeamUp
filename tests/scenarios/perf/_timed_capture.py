"""Run scripts/ops/capture_backup.py as it is for NP-10, and note when its parts ran.

Usage: _timed_capture.py OPS_DIRECTORY MARKS_DIRECTORY HOLD_SECONDS [capture options]

After the first step of the online copy it waits until the scenario has completed one
write that it sent since then. So a source write always overlaps the snapshot, and a
snapshot that blocks the writer fails.
"""

import json
import sqlite3
import sys
from functools import partial
from pathlib import Path
from time import perf_counter, sleep


def main():
    ops, marks, hold_seconds = sys.argv.pop(1), Path(sys.argv.pop(1)), float(sys.argv.pop(1))
    sys.path.insert(0, ops)
    import capture_backup

    times = {"held": 0.0, "restore_test": 0.0}

    def wait_for_a_write():
        started = perf_counter()
        (marks / "copying").touch()
        while not (marks / "written").exists():
            if perf_counter() - started > hold_seconds:
                raise TimeoutError("no source write during the snapshot")
            sleep(0.001)
        times["held"] = perf_counter() - started

    class LiveCopy(sqlite3.Connection):
        def backup(self, target, *, progress, **options):
            def step(*state):
                progress(*state)
                if not (marks / "copying").exists():
                    wait_for_a_write()

            super().backup(target, progress=step, **options)

    def timed(name, call):
        def run(*args, **options):
            started = perf_counter()
            result = call(*args, **options)
            ended = perf_counter()
            times[name] = [started, ended] if name == "snapshot" else ended - started
            return result

        return run

    sqlite3.connect = partial(sqlite3.connect, factory=LiveCopy)
    capture_backup.snapshot_database = timed("snapshot", capture_backup.snapshot_database)
    capture_backup.restore_test = timed("restore_test", capture_backup.restore_test)
    status = capture_backup.main()
    (marks / "times.json").write_text(json.dumps(times))
    return status


if __name__ == "__main__":
    raise SystemExit(main())
