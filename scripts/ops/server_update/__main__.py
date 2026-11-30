"""Package an offline Server release or run the independent deployment worker."""

import argparse
import logging
import os
import sys
import threading
from pathlib import Path

from .artifact import ARCHITECTURES, package
from .host import UpdateConfig, check_private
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
    args = parser.parse_args()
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
            config.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            check_private(config.state_dir)
            check_private(config.socket.parent)
            with worker_lock(config.state_dir):
                worker = Worker(config)
                if args.operation == "acknowledge-recovery":
                    worker.acknowledge_recovery()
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
    except (OSError, ValueError, TypeError) as exc:
        print(f"Server update: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
