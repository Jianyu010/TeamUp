"""Replay the reconciliation ledger in a restored database, with the release that will run."""

import argparse
import json
import os
import stat
from collections.abc import Callable
from pathlib import Path

from scripts.ops.snapshot_sqlite import entry_mode

PROCESSES = Path("/proc")
RECORD = "reconciliation.json"
_ENVIRONMENT = {"PATH": os.defpath}


def _options(argv: list[str]) -> argparse.Namespace | None:
    """The options of a serving ``teamup-server`` command line; None for anything else."""
    for index, token in enumerate(argv):
        module = token == "teamup_server.main" and argv[index - 1] == "-m"
        if module or Path(token).name == "teamup-server":
            break
    else:
        return None
    options = argv[index + 1:]
    if not options or not options[0].startswith("-"):
        return None  # a subcommand such as maintenance-notice does not serve
    # Like the Server's own parser: "--name value", "--name=value", and the last one counts.
    parser = argparse.ArgumentParser(add_help=False, exit_on_error=False)
    parser.add_argument("--db")
    parser.add_argument("--reconciliation-ledger")
    try:
        return parser.parse_known_args(options)[0]
    except argparse.ArgumentError:
        return None


def running_ledgers(database: Path) -> dict[Path | None, set[int]]:
    """The ledger of each running Server of this database, with the owners of the processes.

    The command line of the process is what the service really started, whatever
    unit, drop-in or wrapper it came from. ``None`` stands for no ledger.
    """
    found: dict[Path | None, set[int]] = {}
    try:
        processes = list(PROCESSES.iterdir())
    except OSError:
        return found
    for process in processes:
        if not process.name.isdecimal():
            continue
        try:
            argv = os.fsdecode((process / "cmdline").read_bytes()).split("\0")[:-1]
            options = _options(argv)
            if options is None or options.db is None:
                continue

            def absolute(value: str, process: Path = process) -> Path:
                path = Path(value)
                if not path.is_absolute():
                    path = Path(os.readlink(process / "cwd")) / path
                return Path(os.path.realpath(path))

            if absolute(options.db) != Path(os.path.realpath(database)):
                continue
            ledger = options.reconciliation_ledger
            owner = process.stat().st_uid
            found.setdefault(None if ledger is None else absolute(ledger), set()).add(owner)
        except OSError:
            continue  # it has ended, or it belongs to somebody else
    return found


def settle(job: dict, running: dict[Path | None, set[int]]) -> dict:
    """What is known about the ledger: recorded before the stop, or seen in use since."""
    known = job.get("ledger")
    paths = set(running) if known is None else {known["path"] and Path(known["path"]), *running}
    if not paths:
        raise ValueError("it is not known whether the Server uses a reconciliation ledger")
    ledgers = paths - {None}
    if len(ledgers) > 1:
        raise ValueError("the Server was started with different reconciliation ledgers")
    if not ledgers:
        return {"path": None, "found": False}
    ledger = ledgers.pop()
    if known is not None and known["path"] == str(ledger):
        return known
    return describe(ledger)


def describe(ledger: Path) -> dict:
    """The Server creates the file with the first decision, so it can be absent."""
    return {"path": str(ledger), "found": entry_mode(ledger) is not None}


def to_replay(job: dict) -> Path | None:
    """The ledger to replay; None without one, or while no decision was ever recorded."""
    known = job.get("ledger")
    if known is None:
        raise ValueError("it is not known whether the Server uses a reconciliation ledger")
    if known["path"] is None:
        return None
    ledger = Path(known["path"])
    # A file that is gone is no reason to go on: the release refuses it.
    return None if not known["found"] and entry_mode(ledger) is None else ledger


def server_command(job: dict) -> Path:
    return Path(job["previous_release"]) / ".venv/bin/teamup-server"


def is_usable(job: dict, ledger: Path, owners: set[int]) -> bool:
    """Whether this worker can replay it; asked while the Server still runs."""
    mode = entry_mode(ledger)
    return (
        owners == {os.geteuid()}
        and os.access(server_command(job), os.X_OK)
        and (mode is None or stat.S_ISREG(ledger.stat().st_mode) and os.access(ledger, os.R_OK))
    )


def replay(job: dict, ledger: Path, database: Path, run: Callable) -> dict:
    """Run the command of the release that will serve; anything but its summary is a failure."""
    output = run(
        [server_command(job), "reconcile-restore", "--db", database, "--ledger", ledger],
        code="reconciliation_failed",
        output=True,
        env=_ENVIRONMENT,
    ).stdout
    summary = json.loads(output)
    if not isinstance(summary, dict) or type(summary.get("reconciled_seq")) is not int:
        raise ValueError("reconcile-restore reported no result")
    return summary


def to_check(summary: dict) -> dict:
    """Everything that the release asks an operator to check, whatever it is called."""
    return {key: value for key, value in summary.items() if key.endswith("_to_check") and value}


def read_record(directory: Path) -> dict | None:
    path = directory / RECORD
    if entry_mode(path) is None:
        return None
    record = json.loads(path.read_text())
    if not isinstance(record, dict) or not {"file", "sha256", "to_check"} <= set(record):
        raise ValueError(f"{RECORD} is damaged")
    return record
