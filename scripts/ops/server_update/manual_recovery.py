"""Finish a failed recovery at an operator's request, with the worker's own operations."""

import logging
import os
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from time import sleep

from scripts.ops.snapshot_sqlite import entry_mode

from . import reconciliation
from .host import (
    FRESH,
    LOOK_AGAIN_SECONDS,
    LOOKS,
    MAIN,
    TAKEN,
    Host,
    UpdateConfig,
    equal_files,
    file_digest,
    fsync_directory,
    has_content,
    is_snapshot,
    record_set,
    unused_name,
)
from .split_sets import (
    ORIGINAL,
    PARTIAL,
    WRITES,
    Split,
    describe_split,
    is_beginning,
    split_sets,
)
from .worker import Jobs

LOGGER = logging.getLogger(__name__)
_CHUNK = 1024 * 1024
_SPARE_BYTES = 16 * 1024 * 1024  # job records and SQLite's own small files


@dataclass(frozen=True)
class _Files:
    """What the live location and the job directory hold; every look has succeeded."""

    live: bool
    displaced: bool
    same: bool
    published: bool
    in_place: bool
    foreign: bool
    unsure: bool
    stale: bool


def _sidecar(database: Path, suffix: str) -> Path:
    return Path(f"{database}{suffix}")


def _present(database: Path, suffixes=("", *WRITES, "-shm")) -> list[str]:
    return [s for s in suffixes if entry_mode(_sidecar(database, s)) is not None]


def _has_writes(database: Path) -> bool:
    """Whether a WAL or a journal holds something that is not in the main file."""
    return any(has_content(_sidecar(database, suffix)) for suffix in WRITES)


def _copy(source: Path, target: Path) -> None:
    with source.open("rb") as original, target.open("wb") as copy:
        os.fchmod(copy.fileno(), 0o600)
        shutil.copyfileobj(original, copy, _CHUNK)
        copy.flush()
        os.fsync(copy.fileno())


def _megabytes(size: int) -> str:
    return f"{-(-size // 1_000_000)} MB"


def _checked_job(job: object) -> dict:
    """Refuse a damaged job before one of its values is used as a path."""

    def text(value: object) -> bool:
        return isinstance(value, str) and value != "" and "\0" not in value

    if job is None:
        raise ValueError("there is no deployment job")
    job = job if isinstance(job, dict) else {}
    release = job.get("release")
    valid = {key: text(job.get(key)) for key in ("job_id", "state", "phase", "previous_version")}
    valid["job_id"] = valid["job_id"] and Path(job["job_id"]).name == job["job_id"] != ".."
    valid["release"] = isinstance(release, dict) and text(release.get("version"))
    for key in ("candidate", "previous_release"):
        valid[key] = text(job.get(key)) and Path(job[key]).is_absolute()
    valid["snapshot_digest"] = "snapshot_digest" not in job or text(job["snapshot_digest"])

    def known(ledger):
        return (
            isinstance(ledger, dict)
            and isinstance(ledger.get("found"), bool)
            and "path" in ledger
            and (
                ledger["path"] is None
                or text(ledger["path"]) and Path(ledger["path"]).is_absolute()
            )
        )

    seen = job.get("ledgers_seen", [])
    valid["ledger"] = "ledger" not in job or known(job["ledger"])
    valid["ledgers_seen"] = isinstance(seen, list) and all(map(known, seen))
    valid["restore_database"] = isinstance(job.get("restore_database", False), bool)
    if text(job.get("state")) and job["state"] != "rollback_failed":
        raise ValueError("the latest deployment is not in rollback_failed")
    damaged = [key for key, good in valid.items() if not good]
    if damaged:
        raise ValueError(f"the latest deployment job is damaged: {', '.join(damaged)}")
    if job.get("operator_recovered", False):
        raise ValueError("the recovery of the latest deployment is acknowledged")
    return job


class ManualRecovery:
    """Must be used under the worker lock."""

    def __init__(self, config: UpdateConfig, report: Callable[[str], None] = print):
        self.jobs = Jobs(config.state_dir, create=False)
        self.host = Host(config)
        self.report = report
        self.job = _checked_job(self.jobs.load())
        self.live = config.database
        self.directory = config.state_dir / self.job["job_id"]
        self.snapshot = self.directory / "quiesced.sqlite3"
        self.prepared = self.directory / "restore.sqlite3"
        self.displaced = self.directory / "displaced.sqlite3"
        self.partial = self.directory / PARTIAL
        self.fresh = self.directory / FRESH
        self.ledger: Path | None = None
        self.undecided: str | None = None

    def run(
        self, *, apply: bool, keep_live: bool = False,
        ledger: Path | None = None, no_ledger: bool = False,
    ) -> None:
        job = self.job
        self.report(
            f"Job {job['job_id']}: {job['release']['version']} failed,"
            f" previous version {job['previous_version']}."
        )
        self.report(f"Live database: {self.live}")
        self.report(f"Job directory: {self.directory}")
        self.host.ensure_paths(recovering_database=True)
        self._choose_ledger(ledger, no_ledger)
        files = self._look()
        split = self._split_sets()
        # Without a live database there is still something to restore.
        ready = job["phase"] == "recovery_ready" and files.live
        self._describe(files, split)
        describe_split(split, self.directory, self.live, self.report)
        described = self._describe_checks(None)
        if not self.host.is_down():
            raise ValueError("the application service is listening. Stop it first")
        self.host.check_guard_owner(job)
        restore = self._must_restore(ready=ready)
        if restore and self.undecided is not None:
            raise ValueError(self.undecided)
        if not restore:
            self.ledger = None
        if not self._is_reconciled():
            ready = False
        kept = self._keeps_newer_writes(files, keep_live) if restore else False
        self._describe_plan(files, split, restore=restore, kept=kept, ready=ready)
        if not apply:
            self.report("Nothing was changed. Run the command again with --apply to do this.")
            return
        replayed = False
        if not ready:
            # A recorded "recovery_ready" says that the restored database is in place.
            phase = "recovery_ready" if job["phase"] == "recovery_ready" else "recovering"
            self._save(phase=phase, restore_database=restore)
            self.host.arm_recovery_guard(job)
            # The guard stops a start from now on; what started before is seen here.
            if not self.host.is_down():
                raise ValueError("the application service is listening. Stop it first")
            if restore:
                kept = self._restore(keep_live)
                if self.ledger is not None and not self._is_reconciled():
                    replayed = True
                    self.host.reconcile_in_place(job, self.ledger)
            self.host.switch(Path(job["previous_release"]))
            self.host.check_prepared_recovery(job)
            self._save(phase="recovery_ready")
            if not self._is_reconciled():
                raise ValueError("the reconciliation ledger changed. Run the command again")
        self.host.release_recovery_guard(job)
        LOGGER.info("Recovery of server update %s is prepared", job["job_id"])
        if (left := self._split_sets()) != split:
            # The files have other paths now.
            describe_split(left, self.directory, self.live, self.report)
        if kept:
            change = "got the ledger's decisions" if replayed else "was not changed"
            self.report(f"The live database {change}. It keeps its newer writes.")
        self._describe_checks(described)
        start = (
            "Start the application service, check that it reports version"
            f" {job['previous_version']}, then run acknowledge-recovery"
        )
        beside = [str(path) for paths in left.alone for path in paths if path.parent == self.live.parent]
        if beside:
            self.report(
                "Not finished. Do not start the application service: it can use or delete"
                f" {', '.join(beside)}, which is not known to belong to the live database."
                f" Move it to a new directory in {self.directory} and run this command again."
            )
        elif left.alone:
            self.report(
                f"Not finished: check the files that are named above. {start} --files-checked."
            )
        else:
            self.report(f"Done. {start}.")

    def _choose_ledger(self, ledger: Path | None, no_ledger: bool) -> None:
        """Take what the worker saw in the running Server, or else what the operator says."""
        known = [self.job.get("ledger"), *self.job.get("ledgers_seen", [])]
        if no_ledger:
            for entry in known:
                if entry is not None and entry["path"] is not None:
                    raise ValueError(
                        f"the Server ran with the reconciliation ledger {entry['path']}"
                    )
            self.job["ledger"] = {"path": None, "found": False}
        elif ledger is not None:
            if entry_mode(ledger) is None:
                raise ValueError("the file given with --ledger does not exist")
            place = os.path.realpath(ledger)
            kept = [entry for entry in known if entry and entry["path"] == place and "held" in entry]
            self.job["ledger"] = max(
                kept, key=lambda entry: entry["held"]["length"],
                default={"path": str(ledger), "found": True},
            )
        if no_ledger or ledger is not None:
            self.job["ledgers_seen"] = []  # the operator has decided
        try:
            self.ledger = reconciliation.to_replay(self.job)
        except reconciliation.Undecided as error:
            self.undecided = (
                f"{error} Look at the start command of the service. Add --ledger with the path"
                " after --reconciliation-ledger there, or --no-ledger if it has no such option"
            )
        except reconciliation.Shortened as error:
            self.undecided = str(error)

    def _is_reconciled(self) -> bool:
        """Exactly the ledger as it is now: a file may have been put back in its place."""
        return self.ledger is None or self.host.is_reconciled(self.job, self.ledger)

    def _describe_checks(self, described: dict | None) -> dict | None:
        """Name what an operator has to check, without the identifiers in it."""
        record = self.host.live_record(self.job)
        if record is None or record == described:
            return record
        place = self.directory / reconciliation.RECORD
        self.report(
            f"The reconciliation ledger {record['ledger']['path']} was replayed. Result: {place}"
        )
        for name, entries in record["to_check"].items():
            size = f" ({len(entries)} entries)" if isinstance(entries, (list, dict)) else ""
            self.report(f"Check what is listed there as {name}{size}.")
        if record.get("earlier_result_lost"):
            self.report(
                "An earlier replay was stopped before its result was kept, so the lists can be"
                " incomplete. Check the members of every room."
            )
        return record

    def _save(self, **changes) -> None:
        self.job.update(changes)
        self.jobs.save(self.job)

    def _must_restore(self, *, ready: bool) -> bool:
        """The worker's rule, but an unrecorded decision is not taken for "no"."""
        current = self.host.current_release()
        candidate = Path(self.job["candidate"])
        previous = Path(self.job["previous_release"])
        if current not in (previous, candidate):
            raise ValueError("current points outside the failed deployment")
        if ready:
            self.host.check_prepared_recovery(self.job)
        elif current == candidate:
            return True
        if "restore_database" not in self.job:
            raise ValueError("it is not recorded whether the candidate used the database")
        return self.job["restore_database"]

    def _look(self) -> _Files:
        live = entry_mode(self.live) is not None
        displaced = entry_mode(self.displaced) is not None
        prepared = self.host.has_unplaced_copy(self.job)
        same = live and displaced and self.live.samefile(self.displaced)
        published = live and displaced and not same and not prepared
        recorded = live and self.host.is_restored_file(self.job)
        # An earlier restore without the ledger's decisions, which nobody used.
        stale = (
            self.ledger is not None and live and not same
            and not self._is_reconciled()
            and self.host.is_unreconciled_copy(self.job)
        )
        if stale:
            return _Files(live, displaced, same, False, False, False, False, True)
        unsure = recorded and (same or prepared)
        in_place = live and not unsure and (
            published or recorded or self.job["phase"] == "recovery_ready"
        )
        # Until then, the live files are the candidate's only while none of its
        # sidecars was displaced and no other main file has taken the live name.
        # Without a live main file, nothing shows whose the live sidecars are.
        writes = _has_writes(self.live)
        moved = _has_writes(self.displaced) or any(
            has_content(_sidecar(self.live, suffix))
            for suffix in _present(self.displaced, WRITES)
        )
        # Nor whether a live main file belongs to sidecars that were displaced alone.
        orphans = not displaced and _has_writes(self.displaced)
        foreign = not in_place and (
            (live and not same and (displaced or orphans)) or (writes and (moved or not live))
        )
        return _Files(live, displaced, same, published, in_place, foreign, unsure, False)

    def _used(self) -> bool:
        if _has_writes(self.live):
            return True
        if (record := self.host.live_record(self.job)) is not None:
            return record["in_place"] or file_digest(self.live) != record["sha256"]
        return not is_snapshot(self.live, self.snapshot)

    def _keeps_newer_writes(self, files: _Files, keep_live: bool) -> bool:
        """Whether the restored database is in place and somebody wrote to it."""
        if "snapshot_digest" not in self.job:
            raise ValueError("the job has no verified snapshot")
        if file_digest(self.snapshot) != self.job["snapshot_digest"]:
            raise ValueError("the snapshot does not match its recorded digest")
        if files.unsure:
            raise ValueError(
                "the live database has the recorded number of the restored one, but the"
                " other files show that the restore was not finished. Nothing is changed."
                " To go on without this record, rename restored-file in the job"
                " directory and run this again"
            )
        if not files.in_place or not self._used():
            if keep_live:
                raise ValueError(
                    "--keep-live-database is only for a used database in the place of"
                    " the restored one. This is another state"
                )
            return False
        if files.same or not (keep_live or self._is_recorded(files)):
            raise ValueError(
                "the live database is neither the snapshot nor recorded as the file"
                " that this job restored. Nothing is restored over it. Look at a copy"
                " of it. To go on with it, add --keep-live-database. Otherwise move"
                " it, with every sidecar, to a new directory and run this again"
            )
        return True

    def _is_recorded(self, files: _Files) -> bool:
        # A restore that was not recorded as finished leaves a displaced file, unless
        # its record says that there was none to displace.
        finished = files.displaced or self.job["phase"] == "recovery_ready"
        return self.host.is_restored_file(self.job, displaced_nothing=not finished)

    def _describe(self, files: _Files, split: Split) -> None:
        if files.displaced and (
            not files.same or _has_writes(self.displaced) or files.in_place
        ):
            holder = self.displaced
        else:
            holder = self.live
        if split.alone:
            places = [str(path) for path in split.mains]
            places += [str(path) for sidecars in split.alone for path in sidecars]
            self.report(
                "It is not known which of these files hold the candidate's writes:"
                f" {', '.join(places)}"
            )
        elif files.in_place and not files.displaced and self.job.get("restore_database"):
            self.report("The displaced database with the candidate's writes is missing.")
        elif entry_mode(holder) is None:
            self.report("The candidate's database is missing: there is no live or displaced one.")
        else:
            self.report(f"The candidate's writes, if it made any, are in: {self._names(holder)}")
        if not files.live:
            self.report("There is no live database.")
        stopped = [self.partial] if entry_mode(self.partial / MAIN) is not None else []
        if entry_mode(self.directory / TAKEN) is not None:
            stopped.append(self.directory / TAKEN)
        for kept in sorted(self.directory.glob("set-aside-*")) + stopped:
            self.report(f"Kept by an earlier run: {kept}")
        for left in self._temporaries():
            self.report(f"Unfinished copy of a stopped run; a restore removes it: {left}")
        for left in sorted(self.directory.glob(".teamup-*")):
            self.report(f"Left by a stopped preparation, remove it if none is running: {left}")

    def _split_sets(self) -> Split:
        restored = self.host.has_restored_database(self.job)
        return split_sets(self.directory, self.live, restored=restored)

    def _describe_plan(self, files: _Files, split: Split, *, restore: bool, kept: bool, ready: bool) -> None:
        if not restore:
            self.report("The candidate never ran on the database. The database stays as it is.")
        elif kept and not self._is_recorded(files):
            self.report(
                "The live database is kept because --keep-live-database asks for it."
                " No record shows that this job restored it."
            )
        elif kept:
            self.report("The restored database is in place and was used. It stays as it is.")
        elif files.in_place:
            self.report("The restored database is in place and unchanged.")
        else:
            if files.foreign:
                if not files.live:
                    found = "Left without a main database"
                elif files.displaced:
                    found = "Another program wrote to"
                else:
                    found = "Written by the candidate or by another program"
                self.report(f"{found}: {self._names(self.live)}")
                self.report(f"To do: move those files to {unused_name(self.directory)}.")
            self.report("To do: put the verified snapshot in place of the live database.")
            if files.stale:
                self.report("The live database was restored without all decisions of the ledger.")
            elif (files.displaced or files.live and not files.foreign) and not split.alone:
                self.report(
                    f"The candidate's writes will then be in {self.displaced}, with its sidecars."
                )
            self._check_space(files)
        if not self._is_reconciled():
            self.report(
                f"To do: replay the reconciliation ledger {self.ledger} with reconcile-restore of"
                f" {self.job['previous_release']}, "
                + ("in the live database." if kept else "before the snapshot is put in place.")
            )
        if not ready:
            self.report(f"To do: point current to {self.job['previous_release']}.")
        self.report("To do: remove recovery.pending if it is there. No service is started.")

    @staticmethod
    def _names(database: Path) -> str:
        return ", ".join(str(_sidecar(database, s)) for s in _present(database)) or "no file"

    def _check_space(self, files: _Files) -> None:
        """Refuse before the first change if a copy would not fit."""
        size = self.snapshot.lstat().st_size
        # The restore tool verifies a copy and publishes a second one.
        peak, left = (0, 0) if self._is_prepared() else (2 * size, size)
        if peak and entry_mode(self.prepared) is not None:
            left -= self.prepared.lstat().st_size  # the new copy replaces it
        if files.foreign and files.live:  # without a live main file they are only moved
            sidecars = _present(self.live, WRITES)
            peak = max(peak, left + sum(_sidecar(self.live, s).lstat().st_size for s in sidecars))
        need = peak + _SPARE_BYTES
        removed = [
            file for path in self._temporaries()
            for file in (path.iterdir() if path == self.partial else (path,))
        ]
        free = shutil.disk_usage(self.directory).free + sum(f.lstat().st_size for f in removed)
        self.report(f"Needs up to {_megabytes(need)} of free space; {_megabytes(free)} are free.")
        if free < need:
            raise ValueError(
                f"not enough free space for the job directory: {_megabytes(need)} needed,"
                f" {_megabytes(free)} free"
            )

    def _is_prepared(self) -> bool:
        if self.ledger is not None:
            return self.host.is_prepared(self.job, self.ledger)
        return entry_mode(self.prepared) is not None and is_snapshot(
            self.prepared, self.snapshot
        )

    def _temporaries(self) -> list[Path]:
        """What stopped runs left and nobody needs: copies whose original is in place."""
        copies = [_sidecar(self.fresh, suffix) for suffix in ("", *WRITES, "-shm")]
        if entry_mode(self.partial / MAIN) is None and not self._holds_more():
            copies.append(self.partial)
        return [path for path in copies if entry_mode(path) is not None]

    def _holds_more(self) -> bool:
        """Whether a sidecar in the unfinished copy is not, or no longer, a live one's."""
        return any(
            has_content(copy := _sidecar(self.partial / MAIN, suffix))
            and not is_beginning(copy, _sidecar(self.live, suffix))
            for suffix in WRITES
        )

    def _restore(self, keep_live: bool) -> bool:
        if entry_mode(self.partial / MAIN) is not None:
            self._finish_set(stopped=True)
        if (kept := self.host.settle_taken(self.job, keep=True)) is not None:
            self.report(f"Written by another program during an earlier run, and kept: {kept}")
        found = self.host.file_states(self.job)
        files = self._look()
        kept = self._keeps_newer_writes(files, keep_live)
        self.host.drop_prepared_name(self.job)
        if kept:
            return True
        if not files.in_place:
            # A missing prepared database would make a foreign one look restored,
            # so there is a verified one before the live files change.
            for path in self._temporaries():  # first, because the space check counts on it
                shutil.rmtree(path) if path == self.partial else os.unlink(path)
            if entry_mode(self.partial) is not None:  # its originals have changed or are gone
                os.rename(self.partial, unused_name(self.directory))
                fsync_directory(self.directory)
            for _ in range(LOOKS):
                self._prepare()  # it takes time, except when there is nothing left to do
                if not self.host.has_changed(found, self.host.file_states(self.job)):
                    break
                sleep(LOOK_AGAIN_SECONDS)
                found = self.host.file_states(self.job)
                files = self._look()
            else:
                raise ValueError("another program is writing to the live database. Stop it")
            if files.foreign:
                LOGGER.warning("Live database is not known to belong to the displaced files; setting it aside")
                self._set_aside(files)
            shared = _sidecar(self.live, "-shm")
            if entry_mode(self.live) is None and entry_mode(shared) is not None:
                shared.unlink(missing_ok=True)  # it belonged to the set that has moved
        if files.published or not files.in_place:
            self.host.restore_recovery_snapshot(self.job)
        if self._used():
            raise ValueError("the live database changed during the restore. Run this again")
        return False

    def _prepare(self) -> None:
        if self._is_prepared():
            return
        if self.ledger is not None:
            self.host.prepare_reconciled_database(self.job, self.ledger)
            return
        if entry_mode(self.prepared) is None:
            self.host.prepare_restored_database(self.job, self.prepared)
            return
        self.host.prepare_restored_database(self.job, self.fresh)
        os.replace(self.fresh, self.prepared)
        fsync_directory(self.directory)

    def _set_aside(self, files: _Files) -> None:
        """Take the live set out of reach, whole, without a copy of the main file.

        Its sidecars are copied first. The move of the main file then completes
        the set in one step, and leaves no live name for a later writer.
        """
        if not files.live:
            aside = unused_name(self.directory)
            aside.mkdir(mode=0o700)
            self._move_sidecars(aside)
            if entry_mode(self.live) is not None:
                raise ValueError("another program is writing to the live database. Stop it")
            return
        expected = self.live.lstat()
        self.partial.mkdir(mode=0o700)
        try:
            for suffix in _present(self.live, WRITES):
                _copy(_sidecar(self.live, suffix), _sidecar(self.partial / MAIN, suffix))
            fsync_directory(self.partial)
        except OSError:
            shutil.rmtree(self.partial)  # it must not keep a full disk full
            raise
        os.rename(self.live, self.partial / MAIN)
        self._finish_set(
            stopped=False, known=os.path.samestat(expected, (self.partial / MAIN).lstat())
        )

    def _finish_set(self, *, stopped: bool, known: bool = True) -> None:
        """Give a set its name after its main file has moved.

        Without a live main file, the live sidecars belong to the moved one. They
        take the place of their copies. If they differ, a program wrote in between.
        A sidecar moves under a name of its own and is compared there, because the
        file at the live path can become another one after a look. ``known`` says
        that the main file is the one beside which the sidecars were copied.
        """
        written = not known
        for suffix in WRITES:
            source = _sidecar(self.live, suffix)
            copy = _sidecar(self.partial / MAIN, suffix)
            original = _sidecar(self.partial / ORIGINAL, suffix)
            here = entry_mode(self.live) is None and entry_mode(source) is not None
            copied, taken = entry_mode(copy) is not None, entry_mode(original) is not None
            if here and not taken and (not stopped or copied and equal_files(source, copy)):
                os.rename(source, original)
                taken = True
            if taken and copied and equal_files(original, copy):
                os.replace(original, copy)
            elif not stopped and (taken or copied):
                written = True
                if entry_mode(self.live) is not None:
                    continue  # it can belong to the new live main file, so it stays apart
                if taken:
                    os.replace(original, copy)
                else:
                    os.unlink(copy)
        moved = self.partial / MAIN
        if known:
            apart = _present(self.partial / ORIGINAL, WRITES)
            record_set(moved, [s for s in _present(moved, WRITES) if s not in apart], moved)
        fsync_directory(self.partial)
        fsync_directory(self.live.parent)
        os.rename(self.partial, unused_name(self.directory))
        fsync_directory(self.directory)
        if written:
            raise ValueError("another program is writing to the live database. Stop it")

    def _move_sidecars(self, aside: Path) -> None:
        for suffix in _present(self.live, WRITES):
            os.replace(_sidecar(self.live, suffix), _sidecar(aside / MAIN, suffix))
        for directory in (aside, self.directory, self.live.parent):
            fsync_directory(directory)
