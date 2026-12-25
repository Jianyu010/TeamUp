"""Replay the reconciliation ledger in a restored database, with the release that will run."""

import argparse
import hashlib
import json
import logging
import os
import pwd
import re
import stat
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from scripts.ops.snapshot_sqlite import entry_mode

LOGGER = logging.getLogger(__name__)
PROCESSES = Path("/proc")
RECORD = "reconciliation.json"
_CHUNK = 1024 * 1024
_ENVIRONMENT = {"PATH": os.defpath}


@dataclass(frozen=True)
class Service:
    """What the service manager would start, with every drop-in applied."""

    ledger: Path | None
    user: str


def _serving_options(argv: list[str]) -> list[str] | None:
    """The arguments of a Server's own process; None for any other program.

    A wrapper such as sudo has the same words in its command line, so only the
    program itself counts, or the script or module that a Python interpreter runs.
    """
    if not argv:
        return None
    if Path(argv[0]).name == "teamup-server":
        options = argv[1:]
    elif re.fullmatch(r"python[0-9.]*t?", Path(argv[0]).name):
        rest = iter(argv[1:])
        for token in rest:
            if token in ("-X", "-W"):
                next(rest, None)
            elif token == "-m":
                if next(rest, None) != "teamup_server.main":
                    return None
                break
            elif not token.startswith("-"):
                if Path(token).name != "teamup-server":
                    return None
                break
        options = list(rest)
    else:
        return None
    # The first word of accounts, maintenance-notice and the other commands is their name.
    return options if options and options[0].startswith("-") else None


def _paths(options: list[str]) -> argparse.Namespace | None:
    # Like the Server's own parser: "--name value", "--name=value", and the last one counts.
    parser = argparse.ArgumentParser(add_help=False, exit_on_error=False)
    parser.add_argument("--db")
    parser.add_argument("--reconciliation-ledger")
    try:
        return parser.parse_known_args(options)[0]
    except argparse.ArgumentError:
        return None


def _same_file(path: Path, database: Path) -> bool:
    if os.path.realpath(path) == os.path.realpath(database):
        return True
    try:
        return path.samefile(database)
    except FileNotFoundError:
        return False


def release_of(program: list[str], releases: tuple[Path, ...]) -> Path | None:
    """The release directory that the words of a program name.

    ``current`` does not tell: it may point to another release since the start.
    """
    for word in program:
        for part in (Path(word), *Path(word).parents):
            place = Path(os.path.realpath(part.parent)) / part.name
            if part.is_absolute() and place in releases:
                return place
    return None


def running_ledgers(
    database: Path, is_counted: Callable[[list[str]], bool] = lambda _: True
) -> dict[Path | None, set[int]]:
    """The ledger of each running Server of this database, with the owners of the processes.

    ``is_counted`` gets the program, without the options that follow it.

    The command line of the process is what the service really started. ``None``
    stands for no ledger.
    """
    found: dict[Path | None, set[int]] = {}
    try:
        processes = list(PROCESSES.iterdir())
    except OSError:
        return found
    hidden = 0
    for process in processes:
        if not process.name.isdecimal():
            continue
        try:
            argv = os.fsdecode((process / "cmdline").read_bytes()).split("\0")[:-1]
            serving = _serving_options(argv)
            options = None if serving is None else _paths(serving)
            if options is None or options.db is None:
                continue

            def absolute(value: str, process: Path = process) -> Path:
                path = Path(value)
                return path if path.is_absolute() else Path(os.readlink(process / "cwd")) / path

            if not _same_file(absolute(options.db), database):
                continue
            if not is_counted(argv[: len(argv) - len(serving)]):
                continue
            ledger = options.reconciliation_ledger
            path = None if ledger is None else Path(os.path.realpath(absolute(ledger)))
            found.setdefault(path, set()).add(process.stat().st_uid)
        except PermissionError:
            hidden += 1  # another user's; it may be a Server of this database or not
        except OSError:
            continue  # it has ended
    if hidden and not found:
        LOGGER.warning(
            "No running Server of this database was found; %s processes of other users"
            " could not be read", hidden,
        )
    return found


def definition_command(start_command: tuple[str, ...]) -> list[str] | None:
    """Ask the service manager about the unit that the worker starts; None if it is no unit."""
    words = list(start_command)
    elevated = Path(words[0]).name == "sudo"
    if elevated:
        words = words[1:]
        while words and words[0] in ("-n", "--non-interactive", "--"):
            words = words[1:]
    if not words or Path(words[0]).name != "systemctl":
        return None
    flags = {word for word in words[1:] if word.startswith("-")}
    rest = [word for word in words[1:] if not word.startswith("-")]
    if (
        flags - {"--user", "--system", "--no-block", "--quiet", "-q", "--no-ask-password"}
        or elevated and "--user" in flags
        or len(rest) != 2
        or rest[0] not in ("start", "restart")
    ):
        return None
    scope = ["--user"] if "--user" in flags else []
    # Reading a unit needs no rights, so sudo is left out.
    properties = ["-p", "LoadState", "-p", "ExecStart", "-p", "User"]
    return [words[0], *scope, "show", "--no-pager", *properties, "--", rest[1]]


def read_definition(output: str, database: Path, *, user_unit: bool) -> Service | None:
    """Read what ``systemctl show`` prints; None for anything that is not certain."""
    values: dict[str, list[str]] = {}
    for line in output.splitlines():
        name, _, value = line.partition("=")
        values.setdefault(name, []).append(value)
    if values.get("LoadState") != ["loaded"] or len(values.get("ExecStart", [])) != 1:
        return None
    command = re.fullmatch(
        r"\{ path=(.*?) ; argv\[\]=(.*) ; ignore_errors=.*\}", values["ExecStart"][0]
    )
    # Variables are not expanded there, and quotes are not told from the words themselves.
    if command is None or re.search(r"[$\"'\\]", command[2]):
        return None
    # The words are joined with spaces. All that a Server gets are "--name" options,
    # so a value with spaces goes on until the next one.
    program, *words = re.split(r" (?=--)", command[2])
    if program == command[1]:
        head = [program]
    elif program.startswith(f"{command[1]} "):
        script = program[len(command[1]) + 1:]
        head = [command[1], *(["-m", script[3:]] if script.startswith("-m ") else [script])]
    else:
        return None
    options = [part for word in words for part in _name_and_value(word)]
    serving = _serving_options([*head, *options])
    paths = None if serving is None else _paths(serving)
    if paths is None or paths.db is None or not Path(paths.db).is_absolute():
        return None
    ledger = paths.reconciliation_ledger
    if ledger is not None and not Path(ledger).is_absolute():
        return None
    try:
        if not _same_file(Path(paths.db), database):
            return None
    except OSError:
        return None
    user = user_name(os.geteuid()) if user_unit else (values.get("User") or [""])[0] or "root"
    if user.isdecimal():
        user = user_name(int(user))
    return Service(None if ledger is None else Path(os.path.realpath(ledger)), user)


def _name_and_value(word: str) -> list[str]:
    name, space, value = word.partition(" ")
    return [name, value] if space and "=" not in name else [word]


def user_name(number: int) -> str:
    try:
        return pwd.getpwuid(number).pw_name
    except KeyError:
        return str(number)


class Undecided(ValueError):
    """Only a person can say which ledger holds the decisions since the update."""


def settle(job: dict) -> dict:
    """The one ledger of this job: recorded before the update, and seen in use since."""
    before = [job["ledger"]] if "ledger" in job else []
    since = job.get("ledgers_seen", [])
    known = [*before, *since]
    if not known:
        raise Undecided(
            "it is not recorded whether the application service uses a reconciliation ledger."
        )
    paths = {entry["path"] for entry in known}
    # Decisions of a release that ran without the option are in no ledger at all.
    unrecorded = any(entry["path"] is None for entry in since)
    if len(paths - {None}) > 1 or (unrecorded and paths != {None}):
        raise Undecided(
            f"the reconciliation ledgers differ. Before the update: {_names(before)}."
            f" Since then: {_names(since)}. Decisions since the update are only in the latter;"
            " what a Server without a ledger decided is only in its own database."
        )
    return {"path": max(paths, key=bool), "found": any(entry["found"] for entry in known)}


def _names(known: list[dict]) -> str:
    return ", ".join(entry["path"] or "no ledger" for entry in known) or "not recorded"


def describe(ledger: Path | None) -> dict:
    """The Server creates the file with the first decision, so it can be absent."""
    if ledger is None:
        return {"path": None, "found": False}
    known = {"path": str(ledger), "found": entry_mode(ledger) is not None}
    if known["found"]:
        try:
            known["held"] = _held(ledger)
        except OSError as error:  # a replay will fail; the path must not get lost for this
            LOGGER.warning("The reconciliation ledger %s could not be read: %s", ledger, error)
    return known


def _held(ledger: Path, length: int | None = None) -> dict:
    """The first bytes, or every whole line: a torn last one is no decision, and may be removed."""
    if length is None:
        length = 0
        with ledger.open("rb") as file:
            for line in file:
                length += len(line) if line.endswith(b"\n") else 0
    read = identity(ledger, length)
    return {"length": read["length"], "sha256": read["sha256"]}


def keeps(entry: dict) -> bool:
    """Whether the ledger still begins with what was seen in it."""
    if "held" not in entry:
        return True
    try:
        return _held(Path(entry["path"]), entry["held"]["length"]) == entry["held"]
    except FileNotFoundError:
        return False


def refresh(entry: dict) -> dict:
    """Also what the ledger has got since; one that has lost something stays as it was seen."""
    if entry["path"] is None:
        return entry
    now = describe(Path(entry["path"]))
    try:
        return {**entry, **now} if "held" in now and keeps(entry) else entry
    except OSError:
        return entry


class Shortened(ValueError):
    """The ledger has lost decisions that it held."""


def check_kept(job: dict, ledger: Path) -> None:
    known = [*([job["ledger"]] if "ledger" in job else []), *job.get("ledgers_seen", [])]
    if not all(keeps(entry) for entry in known if entry["path"] == str(ledger)):
        raise Shortened(
            f"the reconciliation ledger {ledger} no longer begins with what it held during the"
            " update. Put the original file back"
        )


def to_replay(job: dict) -> Path | None:
    """The ledger to replay; None without one, or while no decision was ever recorded."""
    known = settle(job)
    if known["path"] is None:
        return None
    ledger = Path(known["path"])
    check_kept(job, ledger)
    # A file that is gone is no reason to go on: the release refuses it.
    return None if not known["found"] and entry_mode(ledger) is None else ledger


def identity(ledger: Path, length: int | None = None) -> dict:
    """What a replay has read: this file with this content, or its first bytes."""
    digest = hashlib.sha256()
    size = 0
    with ledger.open("rb") as file:
        while length is None or size < length:
            chunk = file.read(_CHUNK if length is None else min(_CHUNK, length - size))
            if not chunk:
                break
            size += len(chunk)
            digest.update(chunk)
    return {"path": os.path.realpath(ledger), "length": size, "sha256": digest.hexdigest()}


def is_replayed(record: dict, ledger: Path, *, grown: bool = False) -> bool:
    """Whether the record is about this ledger as it is now, or if ``grown``, as it began."""
    try:
        return identity(ledger, record["ledger"]["length"] if grown else None) == record["ledger"]
    except FileNotFoundError:
        return False


def server_command(job: dict) -> Path:
    return Path(job["previous_release"]) / ".venv/bin/teamup-server"


def obstacle(job: dict, ledger: Path, users: set[str]) -> str | None:
    """Why this worker could not replay it, and what to do; asked before anything stops."""
    own = user_name(os.geteuid())
    if users != {own}:
        return (
            f"the Server runs as {', '.join(sorted(users))} and this worker as {own}."
            " Run both as the same user: set User= and Group= of the worker's unit to the Server's"
        )
    mode = entry_mode(ledger)
    if mode is None:
        return (
            f"the ledger file {ledger} does not exist. Correct the path in the start command, or"
            " put the file back. If the ledger is new and has no decision yet, create it as an"
            " empty file that belongs to the Server's user, with mode 0600"
        )
    if not stat.S_ISREG(ledger.stat().st_mode) or not os.access(ledger, os.R_OK):
        return f"the ledger {ledger} is not a file that {own} can read"
    if not os.access(server_command(job), os.X_OK):
        return f"the installed release has no executable {server_command(job)}"
    return None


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
    if not isinstance(record, dict) or not {
        "file", "sha256", "ledger", "in_place", "replaces", "to_check"
    } <= set(record):
        raise ValueError(f"{RECORD} is damaged")
    return record
