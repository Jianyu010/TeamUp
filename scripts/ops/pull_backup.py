"""Receive and check complete TeamUp SQLite backup generations over SSH."""

import argparse
import fcntl
import hashlib
import json
import math
import os
import re
import shutil
import stat
import subprocess
import sys
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from errno import EDQUOT, EFBIG, ELOOP, ENOSPC
from pathlib import Path
from select import select
from tempfile import TemporaryDirectory
from time import monotonic

SOURCE_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
HOST_ALIAS = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,252}")
GENERATION_NAME = re.compile(r"[0-9]{8}T[0-9]{6}\.[0-9]{6}Z")
ABANDONED_STAGE = re.compile(r"\.teamup-pull-[a-z0-9_]{8}")
EXPIRED_PREFIX = ".teamup-expired-"
GENERATION_FORMAT = "%Y%m%dT%H%M%S.%fZ"
HEX_DIGEST = re.compile(r"[0-9a-f]{64}")
RECEIPT = re.compile(
    rb"TEAMUP_BACKUP_SHA256 ([0-9a-f]{64})\n"
    rb"(?:TEAMUP_BACKUP_LEDGER ([a-z_]{1,32})(?: ([0-9a-f]{64}) ([0-9]{1,18}))?\n)?"
)
UNKNOWN_LEDGER = "unknown"  # Worth a warning; every other problem fails the job.
LEDGER_PROBLEM = re.compile(r"[a-z_]{1,32}")
FILE_FIELDS = {"file", "sha256", "size_bytes"}
MANIFEST = "manifest.json"
MAX_MANIFEST_BYTES = 1024 * 1024
SSH_TIMEOUT_SECONDS = 180
CHUNK = 1024 * 1024
MAX_RECEIPT_BYTES = 512
NO_ROOM = (ENOSPC, EDQUOT, EFBIG)


class BackupError(ValueError):
    """A backup failure with a message safe for the operator journal."""


class RetentionError(BackupError):
    """A published generation whose retention pass failed."""


class LedgerError(BackupError):
    """A published generation without a usable reconciliation ledger."""


def utc_now() -> datetime:
    return datetime.now(UTC)


def utc_timestamp(value: datetime) -> str:
    return value.isoformat(timespec="microseconds").replace("+00:00", "Z")


def snapshot_name(source: str) -> str:
    return f"{source}.sqlite3"


def ledger_name(source: str) -> str:
    return f"{source}.reconciliation.jsonl"


def ledger_problems(entries: dict) -> str:
    """Name each source whose ledger is missing or does not fit its database."""
    return ", ".join(
        f"{source}: {record['ledger']['problem']}"
        for source, record in sorted(entries.items())
        if "ledger" in record
        and record["ledger"]["problem"] not in (None, UNKNOWN_LEDGER)
    )


def ledger_advice(problems: str) -> str:
    if ": untested" not in problems:
        return ""
    return (
        " For untested, set teamup_server in sources.json to the installed command,"
        " and check that the database owner can run it."
    )


def warn_unknown_ledgers(entries: dict) -> None:
    for source, record in sorted(entries.items()):
        if record.get("ledger", {}).get("problem") == UNKNOWN_LEDGER:
            print(
                f"Warning: it is not known whether {source} uses a reconciliation ledger;"
                " none was backed up. Set ledger for it in sources.json",
                file=sys.stderr,
            )


def run_capture(
    command: list[str], stored, timeout_seconds: float
) -> tuple[int, int, bytes]:
    """Run the capture and store its response; return its status, full size and receipt.

    A disk that fills up does not stop the response: the receipt at its end tells
    whether the part that found room holds the whole database. So the receipt itself
    stays in memory, and one that is longer than any valid receipt is cut off. Everything ends at the
    deadline, and a process that SSH leaves behind with the output open is not waited for.
    """
    deadline = monotonic() + timeout_seconds
    size, full, receipt = 0, False, b""
    process = subprocess.Popen(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
    )
    streams = [process.stdout, process.stderr]
    try:
        while streams and (remaining := deadline - monotonic()) > 0:
            # Asked before the look at the pipes: all that SSH wrote is in there by then.
            ended = process.poll() is not None
            ready = select(streams, [], [], 0 if ended else min(remaining, 0.1))[0]
            if not ready:
                if ended:
                    break
                continue
            if not (chunk := ready[0].read(CHUNK)):
                streams.remove(ready[0])
                continue
            if ready[0] is process.stderr:
                receipt = (receipt + chunk)[: MAX_RECEIPT_BYTES + 1]
                continue
            size += len(chunk)
            rest = memoryview(chunk)
            while rest and not full:
                try:
                    rest = rest[os.write(stored.fileno(), rest) :]
                except OSError as exc:
                    if exc.errno not in NO_ROOM:
                        raise
                    full = True
        return process.wait(max(0, deadline - monotonic())), size, receipt
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        process.stdout.close()
        process.stderr.close()


@contextmanager
def private_directory(path: Path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise BackupError(
                "backup directories must be owned by the current user with mode 0700"
            )
        yield fd
    finally:
        os.close(fd)


def private_file(path: Path, *, create: bool = False):
    if create:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.fchmod(fd, 0o600)
            return os.fdopen(fd, "w+b")
        except BaseException:
            os.close(fd)
            raise

    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o600
        ):
            raise BackupError(
                "backup files must be regular, privately owned files with mode 0600"
            )
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


def split_ledger(
    staging: Path, source: str, snapshot, state: str, digest: str, size: int
) -> dict:
    """Move the ledger from the end of the response into its own file.

    The database copy must survive a disk with no room for that, so a local
    failure is recorded like any other problem of the ledger.
    """
    name = ledger_name(source)
    start = os.fstat(snapshot.fileno()).st_size - size
    problem = None if state == "ok" else state
    snapshot.seek(start)
    try:
        with private_file(staging / name, create=True) as ledger:
            shutil.copyfileobj(snapshot, ledger)
            ledger.flush()
            ledger.seek(0)
            if hashlib.file_digest(ledger, "sha256").hexdigest() != digest:
                raise BackupError(f"ledger checksum mismatch for {source}")
            os.fsync(ledger.fileno())
    except OSError:
        (staging / name).unlink(missing_ok=True)
        snapshot.truncate(start)
        return {"problem": "not_copied"}
    snapshot.truncate(start)
    return {"file": name, "sha256": digest, "size_bytes": size, "problem": problem}


def receive_snapshot(
    staging: Path, ssh_config: Path, host: str, source: str, timeout_seconds: float
) -> dict:
    name = snapshot_name(source)
    command = [
        "/usr/bin/ssh",
        "-F",
        str(ssh_config),
        "-o",
        "BatchMode=yes",
        "-o",
        "StrictHostKeyChecking=yes",
        "-o",
        "ClearAllForwardings=yes",
        "--",
        host,
        source,
    ]
    with private_file(staging / name, create=True) as snapshot:
        try:
            status, sent, receipt = run_capture(command, snapshot, timeout_seconds)
        except subprocess.TimeoutExpired:
            raise BackupError(f"SSH capture timed out for {source}") from None
        if status != 0:
            raise BackupError(f"SSH capture failed for {source}")

        if not (match := RECEIPT.fullmatch(receipt)):
            raise BackupError(f"invalid SSH checksum receipt for {source}")
        if match[4] is not None and int(match[4]) >= sent:
            raise BackupError(f"invalid SSH checksum receipt for {source}")
        stored = os.fstat(snapshot.fileno()).st_size
        if stored < sent - int(match[4] or 0):
            raise BackupError(f"no room to store the snapshot of {source}")
        ledger = None
        if match[2] is not None:
            state = match[2].decode("ascii")
            if (state == "none" and match[3] is not None) or (
                state == "ok" and match[3] is None
            ):
                raise BackupError(f"invalid SSH checksum receipt for {source}")
            if match[3] is None:
                ledger = {"problem": state}
            elif stored == sent:
                ledger = split_ledger(
                    staging, source, snapshot, state, match[3].decode("ascii"), int(match[4])
                )
            else:
                snapshot.truncate(sent - int(match[4]))
                ledger = {"problem": "not_copied"}
        size = os.fstat(snapshot.fileno()).st_size
        if size == 0:
            raise BackupError(f"empty snapshot received for {source}")
        snapshot.seek(0)
        digest = hashlib.file_digest(snapshot, "sha256").hexdigest()
        if digest != match.group(1).decode("ascii"):
            raise BackupError(f"snapshot checksum mismatch for {source}")
        os.fsync(snapshot.fileno())
    record = {"file": name, "sha256": digest, "size_bytes": size}
    return record if ledger is None else record | {"ledger": ledger}


def settle_ledgers(root: Path, receipts: dict) -> None:
    """Drop the answer "none", and notice a ledger that is no longer sent without it."""
    earlier: dict = {}
    silent = [
        source
        for source, record in receipts.items()
        if record.get("ledger", {"problem": UNKNOWN_LEDGER})["problem"] == UNKNOWN_LEDGER
    ]
    if silent:
        for stamp, path in list_generations(root):
            try:
                earlier = read_generation(path, stamp)
                break
            except (BackupError, OSError):
                continue
    for source, record in receipts.items():
        if source in silent:
            before = earlier.get(source, {}).get("ledger")
            if before is not None and before["problem"] != UNKNOWN_LEDGER:
                record["ledger"] = {"problem": "not_sent"}
        elif record["ledger"]["problem"] == "none":
            del record["ledger"]


def is_file_record(record: object, name: str, smallest: int) -> bool:
    return (
        isinstance(record, dict)
        and record["file"] == name
        and isinstance(record["sha256"], str)
        and HEX_DIGEST.fullmatch(record["sha256"]) is not None
        and type(record["size_bytes"]) is int
        and record["size_bytes"] >= smallest
    )


def is_ledger_record(record: object, source: str) -> bool:
    if not isinstance(record, dict) or "problem" not in record:
        return False
    problem = record["problem"]
    if problem is not None and not (
        isinstance(problem, str) and LEDGER_PROBLEM.fullmatch(problem)
    ):
        return False
    if set(record) == {"problem"}:
        return problem is not None
    return set(record) == FILE_FIELDS | {"problem"} and is_file_record(
        record, ledger_name(source), 0
    )


def list_generations(root: Path) -> list[tuple[datetime, Path]]:
    generations = []
    for path in root.iterdir():
        if GENERATION_NAME.fullmatch(path.name):
            try:
                stamp = datetime.strptime(path.name, GENERATION_FORMAT).replace(
                    tzinfo=UTC
                )
            except ValueError:
                continue
            generations.append((stamp, path))
    return sorted(generations, reverse=True)


def read_generation(path: Path, stamp: datetime) -> dict:
    with private_directory(path):
        with private_file(path / MANIFEST) as file:
            data = file.read(MAX_MANIFEST_BYTES + 1)
        if len(data) > MAX_MANIFEST_BYTES:
            raise BackupError("generation manifest is too large")
        try:
            manifest = json.loads(data)
        except (ValueError, RecursionError):
            raise BackupError("invalid generation manifest") from None
        if (
            not isinstance(manifest, dict)
            or set(manifest) != {"version", "created_at", "sources"}
            or type(manifest["version"]) is not int
            or manifest["version"] not in (1, 2)
            or manifest["created_at"] != utc_timestamp(stamp)
            or not isinstance(manifest["sources"], dict)
            or not manifest["sources"]
        ):
            raise BackupError("invalid generation manifest")

        entries = manifest["sources"]
        for source, record in entries.items():
            if (
                not SOURCE_LABEL.fullmatch(source)
                or not isinstance(record, dict)
                or set(record) - {"ledger"} != FILE_FIELDS
                or not is_file_record(record, snapshot_name(source), 1)
                or "ledger" in record
                and not (
                    manifest["version"] == 2
                    and is_ledger_record(record["ledger"], source)
                )
            ):
                raise BackupError("invalid generation manifest")

        filenames = {record["file"] for record in stored_files(entries)}
        if {file.name for file in path.iterdir()} != filenames | {MANIFEST}:
            raise BackupError("generation files do not match the manifest")
        for name in filenames:
            with private_file(path / name):
                pass
    return entries


def stored_files(entries: dict) -> list[dict]:
    """The record of every database copy and ledger copy in a generation."""
    ledgers = [record["ledger"] for record in entries.values() if "ledger" in record]
    return [*entries.values(), *(record for record in ledgers if "file" in record)]


def verify_snapshots(
    generation: Path, entries: dict, *, metadata_only: bool = False
) -> None:
    for record in stored_files(entries):
        with private_file(generation / record["file"]) as snapshot:
            if os.fstat(snapshot.fileno()).st_size != record["size_bytes"] or (
                not metadata_only
                and hashlib.file_digest(snapshot, "sha256").hexdigest()
                != record["sha256"]
            ):
                raise BackupError(f"backup file failed verification: {record['file']}")


def clean_abandoned_directories(root: Path) -> None:
    for path in root.iterdir():
        expired = path.name.startswith(EXPIRED_PREFIX) and GENERATION_NAME.fullmatch(
            path.name.removeprefix(EXPIRED_PREFIX)
        )
        if not expired and not ABANDONED_STAGE.fullmatch(path.name):
            continue
        if path.is_symlink() or not path.is_dir():
            continue
        with private_directory(path):
            shutil.rmtree(path)


def prune_generations(root: Path, root_fd: int, now: datetime) -> None:
    clean_abandoned_directories(root)
    daily_candidates = {}
    for stamp, path in list_generations(root):
        if stamp > now:
            continue
        try:
            entries = read_generation(path, stamp)
        except (BackupError, FileNotFoundError, NotADirectoryError):
            continue
        except OSError as exc:
            if exc.errno == ELOOP:
                continue
            raise

        day = stamp.date()
        hourly = now - stamp <= timedelta(days=7)
        daily = (now.date() - day).days <= 30
        if hourly or (daily and day not in daily_candidates):
            daily_candidates.setdefault(day, (path, entries))
            continue
        if daily and (candidate := daily_candidates[day]) is not None:
            try:
                verify_snapshots(*candidate)
            except (BackupError, OSError):
                daily_candidates[day] = (path, entries)
                continue
            if not ledger_problems(candidate[1]):
                daily_candidates[day] = None
            elif not ledger_problems(entries):
                # Keep both: this one is the day's newest pair that can be restored.
                daily_candidates[day] = (path, entries)
                continue

        # A retry can finish cleanup even if deletion was interrupted halfway.
        expired = root / (EXPIRED_PREFIX + path.name)
        path.rename(expired)
        os.fsync(root_fd)
        shutil.rmtree(expired)


def pull(
    root: Path, ssh_config: Path, host: str, sources: list[str], timeout_seconds: float
) -> Path:
    if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
        raise BackupError("SSH timeout must be a positive, finite number of seconds")
    if not HOST_ALIAS.fullmatch(host):
        raise BackupError("invalid SSH host alias")
    with private_directory(root) as root_fd:
        try:
            fcntl.flock(root_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise BackupError("another backup pull holds the repository lock") from None

        with TemporaryDirectory(prefix=".teamup-pull-", dir=root) as staging_name:
            staging = Path(staging_name)
            staging.chmod(0o700)
            receipts = {
                source: receive_snapshot(
                    staging, ssh_config, host, source, timeout_seconds
                )
                for source in sources
            }
            settle_ledgers(root, receipts)
            stamp = utc_now()
            destination = root / stamp.strftime(GENERATION_FORMAT)
            manifest = {
                # A receiver that knows no ledger must refuse these, not half of them.
                "version": 2 if any("ledger" in r for r in receipts.values()) else 1,
                "created_at": utc_timestamp(stamp),
                "sources": receipts,
            }
            data = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode(
                "utf-8"
            )
            if len(data) > MAX_MANIFEST_BYTES:
                raise BackupError("generation manifest is too large")
            with private_file(staging / MANIFEST, create=True) as file:
                file.write(data)
                file.flush()
                os.fsync(file.fileno())
            with private_directory(staging) as stage_fd:
                os.fsync(stage_fd)

            if os.path.lexists(destination):
                raise BackupError("generation already exists")
            os.rename(staging, destination)
            try:
                os.fsync(root_fd)
            except OSError:
                os.rename(destination, staging)
                raise

        warn_unknown_ledgers(receipts)
        ledger_message = ""
        if problems := ledger_problems(receipts):
            ledger_message = f" Reconciliation ledger failed ({problems}).{ledger_advice(problems)}"
        try:
            prune_generations(root, root_fd, stamp)
            os.fsync(root_fd)
        except (BackupError, OSError):
            raise RetentionError(
                f"Generation {destination.name} published. Backup retention failed."
                + ledger_message
            ) from None
        if ledger_message:
            raise LedgerError(f"Generation {destination.name} published.{ledger_message}")
    return destination


def check(
    root: Path, sources: list[str], max_age_hours: float, *, metadata_only: bool = False
) -> Path:
    if not math.isfinite(max_age_hours) or max_age_hours <= 0:
        raise BackupError("maximum age must be a positive, finite number of hours")
    with private_directory(root):
        generations = list_generations(root)
        if not generations:
            raise BackupError("no backup generation exists")
        stamp, generation = generations[0]
        entries = read_generation(generation, stamp)
        if set(entries) != set(sources):
            raise BackupError(
                "latest generation does not contain the configured sources"
            )

        verify_snapshots(generation, entries, metadata_only=metadata_only)

        age = (utc_now() - stamp).total_seconds() / 3600
        if age < 0:
            raise BackupError("latest generation has a future timestamp")
        if age > max_age_hours:
            raise BackupError("latest generation is stale")
        warn_unknown_ledgers(entries)
        if problems := ledger_problems(entries):
            raise BackupError(
                f"latest generation has no usable reconciliation ledger ({problems})."
                + ledger_advice(problems)
            )
    return generation


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    pull_parser = commands.add_parser("pull", help="receive and publish a generation")
    check_parser = commands.add_parser(
        "check", help="verify the latest generation and its age"
    )
    for command in (pull_parser, check_parser):
        command.add_argument("--root", type=Path, required=True)
        command.add_argument("--source", action="append", required=True)
    pull_parser.add_argument("--ssh-config", type=Path, required=True)
    pull_parser.add_argument("--host", required=True)
    pull_parser.add_argument(
        "--ssh-timeout-seconds", type=float, default=SSH_TIMEOUT_SECONDS
    )
    check_parser.add_argument("--max-age-hours", type=float, required=True)
    check_parser.add_argument(
        "--metadata-only",
        action="store_true",
        help="check manifest, sizes, and age without rehashing snapshots",
    )
    args = parser.parse_args(argv)

    try:
        if any(not SOURCE_LABEL.fullmatch(source) for source in args.source):
            raise BackupError("invalid backup source label")
        if len(set(args.source)) != len(args.source):
            raise BackupError("duplicate backup source label")
        if args.command == "pull":
            generation = pull(
                args.root,
                args.ssh_config,
                args.host,
                args.source,
                args.ssh_timeout_seconds,
            )
            print(f"Published backup generation {generation.name}")
        else:
            generation = check(
                args.root,
                args.source,
                args.max_age_hours,
                metadata_only=args.metadata_only,
            )
            print(f"Verified backup generation {generation.name}")
    except (RetentionError, LedgerError) as exc:
        print(exc, file=sys.stderr)
        return 1
    except BackupError as exc:
        print(f"Backup {args.command} failed: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        message = os.strerror(exc.errno) if exc.errno is not None else "local I/O error"
        print(f"Backup {args.command} failed: {message}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
