"""Show or remove an unterminated last line of the reconciliation ledger (#904).

Contract: docs/modules/server-backup.md, "Remove an unterminated last line".
"""

import argparse
from pathlib import Path

from .collaboration import CollaborationError, StorageGuard, ledger_state_offline
from .reconciliation_ledger import (
    UnterminatedLine,
    remove_unterminated_line,
    unterminated_line,
)


def parser() -> argparse.ArgumentParser:
    repair = argparse.ArgumentParser(
        prog="teamup-server repair-ledger",
        description=(
            "Show an unterminated last line of the reconciliation ledger, which a killed "
            "Server can leave. Nothing is changed without --remove. Stop the Server first."
        ),
    )
    repair.add_argument("--db", required=True, type=Path)
    repair.add_argument("--ledger", required=True, type=Path)
    repair.add_argument(
        "--remove", metavar="SHA256",
        help="Remove the line with this SHA-256, after saving it in a new file beside the ledger",
    )
    return repair


def run(args: argparse.Namespace, storage_guard: StorageGuard | None) -> None:
    try:
        with ledger_state_offline(args.db, storage_guard=storage_guard) as (deployment, applied):
            if args.remove is None:
                line = unterminated_line(
                    args.ledger, expected_deployment_id=deployment, applied=applied
                )
                if line is not None:
                    print(_describe(line))
                    print(f"Nothing was changed. To remove the line, add --remove {line.sha256}")
                    return
            elif removed := remove_unterminated_line(
                args.ledger, expected_deployment_id=deployment, applied=applied,
                sha256=args.remove.lower(),
            ):
                line, saved = removed
                print(_describe(line))
                print(f"The line was removed. Its {len(line.data)} bytes are saved in {saved}")
                return
    except CollaborationError as exc:
        if exc.code != "database_busy":
            raise
        raise ValueError(
            "database_busy: a Server or another program has the database open. Stop it first"
        ) from None
    print("Nothing to do: every line of the ledger is complete and verified.")


def _describe(line: UnterminatedLine) -> str:
    if line.complete_record:
        kind = (
            "The line is a complete, valid record: only its newline is missing, so its "
            "decision may have been committed."
        )
    else:
        kind = (
            "The line is not a complete record. A Server that was killed during an append "
            "leaves such a line, and its decision was never committed."
        )
    return (
        f"Line {line.line} has no newline at its end: {len(line.data)} bytes from byte "
        f"{line.offset}, SHA-256 {line.sha256}\n  {line.data!r}\n{kind}\n"
        "If the file was damaged later, by a disk or an incomplete copy, the line can be a "
        "committed decision. Then use a complete copy of the ledger instead."
    )
