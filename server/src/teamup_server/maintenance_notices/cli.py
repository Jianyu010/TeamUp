"""Host-local command for publishing planned maintenance and its outcome."""

import argparse
import json
from pathlib import Path

from . import OUTCOMES, MaintenanceNotices, MaintenanceNoticesUnavailable, Notice


def main(arguments: list[str]) -> None:
    parser = argparse.ArgumentParser(
        prog="teamup-server maintenance-notice", description="Publish TeamUp Server maintenance notices"
    )
    parser.add_argument("--db", required=True, type=Path, help="Configured Server database path")
    commands = parser.add_subparsers(dest="command", required=True)
    announce = commands.add_parser("announce")
    announce.add_argument("--id", required=True)
    announce.add_argument("--starts-at", required=True)
    announce.add_argument("--ends-at", required=True)
    announce.add_argument("--message", required=True)
    finish = commands.add_parser("finish")
    finish.add_argument("--id", required=True)
    finish.add_argument("--outcome", required=True, choices=OUTCOMES)
    finish.add_argument("--if-present", action="store_true")
    args = parser.parse_args(arguments)
    notices = MaintenanceNotices(args.db)
    notice: Notice | None
    try:
        if args.command == "announce":
            notice = notices.announce(args.id, args.starts_at, args.ends_at, args.message)
        else:
            notice = notices.finish(args.id, args.outcome, if_present=args.if_present)
    except (ValueError, MaintenanceNoticesUnavailable) as exc:
        parser.error(str(exc))
    print(json.dumps({"notice": notice}))
