"""Show, finish or remove an unterminated last line of the reconciliation ledger (#904).

Contract: docs/modules/server-backup.md, "Repair an unterminated last line".
"""

import argparse
from pathlib import Path

from .collaboration import CollaborationError, StorageGuard, ledger_state_offline
from .private_paths import PrivatePathError, require_windows_private
from .reconciliation_ledger import (
    UnterminatedLine,
    finish_unterminated_line,
    remove_unterminated_line,
    unterminated_line,
)


def parser() -> argparse.ArgumentParser:
    repair = argparse.ArgumentParser(
        prog="teamup-server repair-ledger",
        description=(
            "Show an unterminated last line of the reconciliation ledger, which a killed "
            "Server can leave. Nothing is changed without --finish or --remove. Stop the Server first."
        ),
    )
    repair.add_argument("--db", required=True, type=Path)
    repair.add_argument("--ledger", required=True, type=Path)
    change = repair.add_mutually_exclusive_group()
    change.add_argument(
        "--finish", metavar="SHA256",
        help="Append the missing newline to the complete record with this SHA-256",
    )
    change.add_argument(
        "--remove", metavar="SHA256",
        help=(
            "Remove the part of a record with this SHA-256, after saving it in a new file "
            "beside the ledger"
        ),
    )
    return repair


_ADVICE = {
    "part": (
        "The line is only a part of a record. If a Server was killed or the power failed "
        "during an append, its decision was never committed, and you can add --remove {sha}\n"
        "If the file was damaged later, by a disk or an incomplete copy, use a complete copy "
        "of the ledger instead."
    ),
    "record": (
        "The line is a complete, valid record: only its newline is missing, and its decision "
        "may have been committed. To append the newline, add --finish {sha}"
    ),
    "newer": (
        "The line is a complete entry that this version does not know: it was written by a "
        "newer version. Install that version again and run its repair-ledger."
    ),
}


def run(args: argparse.Namespace, storage_guard: StorageGuard | None) -> None:
    # Before the database is locked: looking for a line in the database itself would hang.
    if not args.ledger.is_file():
        raise ValueError("--ledger must point to the existing ledger, a regular file")
    if args.ledger.samefile(args.db):
        raise ValueError("--ledger points to the database, not to the ledger")
    if args.remove is not None:
        try:  # On Windows the saved line gets the access rules of this folder.
            require_windows_private(args.ledger.resolve().parent)
        except PrivatePathError as exc:
            raise ValueError(
                f"{exc.category}: the removed line is saved in the ledger's folder, which is "
                "not private to your account. Nothing was changed. Move the ledger to a "
                "private folder first"
            ) from None
    try:
        with ledger_state_offline(args.db, storage_guard=storage_guard) as (deployment, applied):
            print(_repair(args, deployment, applied))
    except CollaborationError as exc:
        if exc.code != "database_busy":
            raise
        raise ValueError(
            "database_busy: a Server or another program has the database open. Stop it first"
        ) from None


def _repair(args: argparse.Namespace, deployment: str, applied: set[str]) -> str:
    if args.finish is not None:
        line = finish_unterminated_line(
            args.ledger, expected_deployment_id=deployment, applied=applied,
            sha256=args.finish.lower(),
        )
        if line is not None:
            return f"{_describe(line)}\nThe missing newline was appended."
    elif args.remove is not None:
        removed = remove_unterminated_line(
            args.ledger, expected_deployment_id=deployment, applied=applied,
            sha256=args.remove.lower(),
        )
        if removed is not None:
            line, saved = removed
            return (
                f"{_describe(line)}\n"
                f"The line was removed. Its {len(line.data)} bytes are saved in {saved}"
            )
    else:
        line = unterminated_line(
            args.ledger, expected_deployment_id=deployment, applied=applied
        )
        if line is not None:
            advice = _ADVICE[line.content].format(sha=line.sha256)
            return f"{_describe(line)}\n{advice}\nNothing was changed."
    return "Nothing to do: every line of the ledger is complete and verified."


def _describe(line: UnterminatedLine) -> str:
    return (
        f"Line {line.line} has no newline at its end: {len(line.data)} bytes from byte "
        f"{line.offset}, SHA-256 {line.sha256}\n  {line.data!r}"
    )
