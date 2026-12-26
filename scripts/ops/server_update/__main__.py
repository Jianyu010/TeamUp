"""Package an offline Server release or run the independent deployment worker."""

import argparse
import logging
import os
import sqlite3
import stat
import sys
import threading
from pathlib import Path

from scripts.ops.snapshot_sqlite import entry_mode

from .artifact import ARCHITECTURES, package
from .host import HostFailure, UpdateConfig, check_private
from .manual_recovery import ManualRecovery
from .worker import Server, Worker, worker_lock


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subcommands = parser.add_subparsers(dest="operation", required=True)
    bundle = subcommands.add_parser(
        "package", help="Bundle a Server wheel with its locked dependency wheels"
    )
    bundle.add_argument("--version", required=True)
    bundle.add_argument("--commit", required=True)
    bundle.add_argument("--architecture", required=True, choices=sorted(ARCHITECTURES))
    bundle.add_argument("--python", required=True, help="Target CPython major.minor")
    bundle.add_argument("--server-wheel", required=True, type=Path)
    bundle.add_argument("--wheelhouse", required=True, type=Path)
    bundle.add_argument("--output-dir", required=True, type=Path)
    serve = subcommands.add_parser("serve", help="Serve the local deployment socket")
    serve.add_argument("--config", required=True, type=Path)
    acknowledge = subcommands.add_parser(
        "acknowledge-recovery", help="Verify and acknowledge a manual recovery"
    )
    acknowledge.add_argument("--config", required=True, type=Path)
    acknowledge.add_argument(
        "--files-checked",
        action="store_true",
        help="Go on although WAL or journal files without their main file are still there",
    )
    restore = subcommands.add_parser(
        "restore-by-hand", help="Finish a recovery that the worker could not finish"
    )
    restore.add_argument("--config", required=True, type=Path)
    restore.add_argument(
        "--apply", action="store_true", help="Do it. Without this, only show the state"
    )
    restore.add_argument(
        "--keep-live-database",
        action="store_true",
        help="Go on with a used live database that has no record of this job's restore",
    )
    ledger = restore.add_mutually_exclusive_group()
    ledger.add_argument(
        "--ledger", type=Path,
        help="Reconciliation ledger of the Server, if the job does not record it or it has moved",
    )
    ledger.add_argument(
        "--no-ledger", action="store_true",
        help="The Server has no reconciliation ledger, and the job does not record that",
    )
    args = parser.parse_args()
    if args.operation == "restore-by-hand" and args.ledger and not args.ledger.is_absolute():
        parser.error("--ledger requires an absolute path")
    logging.basicConfig(level=logging.INFO)
    try:
        if args.operation == "package":
            print(
                package(
                    args.version,
                    args.commit,
                    args.architecture,
                    args.python,
                    args.server_wheel,
                    args.wheelhouse,
                    args.output_dir,
                )
            )
        else:
            os.umask(0o077)
            config = UpdateConfig.read(args.config)
            if args.operation == "restore-by-hand":
                # A wrong state_dir must not become a new, empty one.
                if not stat.S_ISREG(entry_mode(config.state_dir / "jobs.sqlite3") or 0):
                    raise ValueError("state_dir has no deployment jobs")
            else:
                config.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            check_private(config.state_dir)
            check_private(config.socket.parent)
            if args.operation == "restore-by-hand":
                with worker_lock(config.state_dir, create=args.apply):
                    ManualRecovery(config).run(
                        apply=args.apply, keep_live=args.keep_live_database,
                        ledger=args.ledger, no_ledger=args.no_ledger,
                    )
                return 0
            with worker_lock(config.state_dir):
                worker = Worker(config)
                if args.operation == "acknowledge-recovery":
                    worker.acknowledge_recovery(files_checked=args.files_checked)
                else:
                    job = worker.jobs.load() or {}
                    worker.host.ensure_paths(
                        recovering_database=job.get("state") == "rollback_failed"
                        or (
                            job.get("state") == "restarting"
                            and job.get("phase") == "recovering"
                            and job.get("restore_database", False)
                        )
                    )
                    with Server(config.socket, worker) as server:
                        thread = threading.Thread(
                            target=server.serve_forever,
                            name="deployment-socket",
                            daemon=True,
                        )
                        thread.start()
                        try:
                            worker.run()
                        finally:
                            server.shutdown()
                            thread.join()
    except (OSError, ValueError, TypeError, sqlite3.Error, HostFailure) as exc:
        print(f"Server update: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
