"""Capture a validated SQLite snapshot for a restricted SSH backup request.

Where the Server records decisions in a reconciliation ledger, a copy of the ledger
follows the snapshot (docs/modules/server-backup.md, "Backing up the reconciliation
ledger"). The snapshot is sent in any case; a second receipt line tells what is wrong
with the ledger.
"""

import argparse
import fcntl
import hashlib
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep

from snapshot_sqlite import snapshot_database

PROCESSES = Path("/proc")
NO_LEDGER = "none"
UNKNOWN = "unknown"
LOCK_WAIT_SECONDS = 30
MODULE_FLAG = r"-[bBdEhiIOPqRsSuvVx]*m"
CHUNK = 1024 * 1024
# What reconcile-restore says about a ledger that it does not accept. Three of its messages
# with the same beginning are about the host instead.
REFUSAL = re.compile(
    rb"error: Reconciliation blocked: "
    rb"(?!could not read ledger|ledger file is missing|the database lacks an index)"
)


def serving_options(argv: list[str]) -> list[str] | None:
    """The options of a Server's own process; None for any other program.

    A wrapper such as sudo has the same words in its command line, so only the
    program itself counts, or the script or module that a Python interpreter runs.
    """
    if not argv:
        return None
    end = 1
    if Path(argv[0]).name != "teamup-server":
        if not re.fullmatch(r"python[0-9.]*t?", Path(argv[0]).name):
            return None
        while end < len(argv) and argv[end].startswith("-"):
            if re.fullmatch(MODULE_FLAG, argv[end]):
                break
            end += 2 if argv[end] in ("-X", "-W") else 1
        # Flags without a value can share one word with -m, as in "-Im".
        if argv[end + 1 : end + 2] == ["teamup_server.main"] and re.fullmatch(
            MODULE_FLAG, argv[end]
        ):
            end += 2
        elif end < len(argv) and Path(argv[end]).name == "teamup-server":
            end += 1
        else:
            return None
    # The first word of accounts, maintenance-notice and the other commands is their name.
    if end >= len(argv) or not argv[end].startswith("-"):
        return None
    return argv[end:]


def running_ledgers(database: Path) -> list[Path | None]:
    """The ledger of each running Server of this database; None: no such option.

    Only processes of the current user count: any other user could give a process the
    same words, and so have a file of this user sent as the ledger.
    """
    try:
        processes = [path for path in PROCESSES.iterdir() if path.name.isdecimal()]
    except OSError:
        return []
    # Like the Server's own parser: "--name value", "--name=value", and the last one counts.
    parser = argparse.ArgumentParser(add_help=False, exit_on_error=False)
    parser.add_argument("--db", type=Path)
    parser.add_argument("--reconciliation-ledger", type=Path)
    found = []
    for process in processes:
        try:
            if process.stat().st_uid != os.geteuid():
                continue
            argv = os.fsdecode((process / "cmdline").read_bytes()).split("\0")[:-1]
            if (words := serving_options(argv)) is None:
                continue
            options = parser.parse_known_args(words)[0]
            directory = Path(os.readlink(process / "cwd"))
            if options.db is None or not (directory / options.db).samefile(database):
                continue
            ledger = options.reconciliation_ledger
            found.append(None if ledger is None else directory / ledger)
        except (argparse.ArgumentError, OSError):
            continue  # It has ended, or it serves a database that is gone.
    return found


def choose_ledger(
    setting: str | None, running: list[Path | None]
) -> tuple[Path | None, str | None]:
    """The ledger to copy, and a problem if the setting and the Servers do not agree.

    Neither of them saying anything is not the same as "no ledger".
    """
    if setting is None and not running:
        return None, UNKNOWN
    in_use = {None if path is None else Path(os.path.realpath(path)) for path in running}
    if setting is None:
        answers = in_use
    else:
        answers = in_use | {
            None if setting == NO_LEDGER else Path(os.path.realpath(setting))
        }
    if len(answers) <= 1:
        return next(iter(answers), None), None
    candidates = (in_use - {None}) or (answers - {None})
    return candidates.pop() if len(candidates) == 1 else None, "differs"


def copy_ledger(source: Path, copy: Path, deadline: float) -> str | None:
    """Copy the whole lines under the lock that writers take; return what is wrong."""
    try:
        # A named pipe must fail the regular-file check without waiting for a writer.
        ledger = os.fdopen(os.open(source, os.O_RDONLY | os.O_NONBLOCK), "rb")
    except FileNotFoundError:
        return "missing"
    except OSError:
        return "unreadable"
    with ledger:
        if not stat.S_ISREG(os.fstat(ledger.fileno()).st_mode):
            return "unreadable"
        deadline = min(deadline, monotonic() + LOCK_WAIT_SECONDS)
        while True:
            try:
                fcntl.flock(ledger, fcntl.LOCK_SH | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if monotonic() >= deadline:
                    return "unreadable"
                sleep(0.02)
            except OSError:
                return "unreadable"
        size = whole = 0
        try:
            copy.touch(mode=0o600, exist_ok=False)
            with copy.open("r+b") as target:
                while chunk := ledger.read(CHUNK):
                    target.write(chunk)
                    if b"\n" in chunk:
                        whole = size + chunk.rindex(b"\n") + 1
                    size += len(chunk)
                target.truncate(whole)
        except OSError:
            copy.unlink(missing_ok=True)
            return "not_copied"
    return None if whole == size else "incomplete"


def restore_test(
    command: Path | None, snapshot: Path, ledger: Path, deadline: float
) -> str | None:
    """Let the Server's own release restore the pair, in the snapshot itself.

    Only its own words about the ledger are a refusal. Any other failure, such as a
    missing program or a full disk, says nothing about the pair.
    """
    remaining = deadline - monotonic()
    if command is None or not command.is_absolute() or remaining <= 0:
        return "untested"
    try:
        result = subprocess.run(
            [command, "reconcile-restore", "--db", snapshot, "--ledger", ledger],
            cwd=snapshot.parent,
            env={"PATH": os.defpath},
            stdin=subprocess.DEVNULL,
            # It names members and paths, which do not belong in a receipt.
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=remaining,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "untested"
    if result.returncode == 0:
        return None
    refused = result.returncode == 2 and REFUSAL.search(result.stderr)
    return "refused" if refused else "untested"


def send(path: Path) -> str:
    """Write the file to the response and return its digest."""
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
        stream.seek(0)
        shutil.copyfileobj(stream, sys.stdout.buffer)
    sys.stdout.buffer.flush()
    return digest


def capture(args: argparse.Namespace, staging: Path) -> list[str]:
    """Send the snapshot, then the ledger if there is one; return the receipt."""
    deadline = monotonic() + args.timeout_seconds
    snapshot, copy = staging / "snapshot.sqlite3", staging / "ledger.jsonl"
    snapshot_database(args.source, snapshot, timeout_seconds=args.timeout_seconds)
    # Only now: a ledger that is older than the snapshot can lack its last decisions.
    source, problem = choose_ledger(args.ledger, running_ledgers(args.source))
    if source is not None:
        problem = copy_ledger(source, copy, deadline) or problem

    receipt = [f"TEAMUP_BACKUP_SHA256 {send(snapshot)}"]
    if problem == UNKNOWN:
        if args.teamup_server is not None:
            # The release refuses an empty ledger for a database that applied decisions.
            try:
                copy.touch(mode=0o600)
                verdict = restore_test(args.teamup_server, snapshot, copy, deadline)
            except OSError:
                verdict = "untested"
            problem = {None: UNKNOWN, "refused": "needed"}.get(verdict, verdict)
        return [*receipt, f"TEAMUP_BACKUP_LEDGER {problem}"]
    if not copy.exists():
        if source is None and problem is None and args.ledger is None:
            return receipt
        return [*receipt, f"TEAMUP_BACKUP_LEDGER {problem or NO_LEDGER}"]
    size, digest = copy.stat().st_size, send(copy)
    # The snapshot has been sent, so the test may change it instead of a second copy.
    problem = problem or restore_test(args.teamup_server, snapshot, copy, deadline)
    return [*receipt, f"TEAMUP_BACKUP_LEDGER {problem or 'ok'} {digest} {size}"]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--scratch", type=Path, default=Path("/dev/shm"))
    parser.add_argument("--timeout-seconds", type=float, default=120)
    parser.add_argument(
        "--ledger", help='the Server\'s reconciliation ledger, or "none" if it has none'
    )
    parser.add_argument(
        "--teamup-server", type=Path, help="installed command for the restore test"
    )
    args = parser.parse_args()

    try:
        with TemporaryDirectory(prefix="teamup-capture-", dir=args.scratch) as staging:
            receipt = capture(args, Path(staging))
        print("\n".join(receipt), file=sys.stderr)
    except (OSError, ValueError, sqlite3.Error):
        print(
            "Snapshot capture failed. Check source access and integrity.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
