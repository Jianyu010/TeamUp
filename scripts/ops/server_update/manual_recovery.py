"""Finish a failed recovery at an operator's request, with the worker's own operations."""

import logging
import os
import shutil
import stat
from collections.abc import Callable
from dataclasses import dataclass
from itertools import count
from pathlib import Path

from scripts.ops.snapshot_sqlite import entry_mode

from .host import Host, UpdateConfig, file_digest, fsync_directory
from .worker import Jobs

LOGGER = logging.getLogger(__name__)
_WRITES = ("-wal", "-journal")
_MAIN = "database.sqlite3"
_CHUNK = 1024 * 1024
_BEING_WRITTEN = "another program is writing to the live database. Stop it"
# The file change counter, and the counter and library version of the last write.
_REWRITTEN_HEADER = (slice(24, 28), slice(92, 100))


@dataclass(frozen=True)
class _Files:
    """What the live location and the job directory hold; every look has succeeded."""

    live: bool
    displaced: bool
    same: bool
    published: bool
    in_place: bool
    foreign: bool


def _sidecar(database: Path, suffix: str) -> Path:
    return Path(f"{database}{suffix}")


def _present(database: Path, suffixes=("", *_WRITES, "-shm")) -> list[str]:
    return [s for s in suffixes if entry_mode(_sidecar(database, s)) is not None]


def _has_writes(database: Path) -> bool:
    """Whether a WAL or a journal holds something that is not in the main file."""
    return any(
        _sidecar(database, suffix).lstat().st_size > 0
        for suffix in _present(database, _WRITES)
    )


def _equal(left, right, *, ignored=()) -> bool:
    left.seek(0)
    right.seek(0)
    while True:
        chunks = [bytearray(left.read(_CHUNK)), bytearray(right.read(_CHUNK))]
        for chunk in chunks:
            for field in ignored:
                chunk[field] = bytes(len(chunk[field]))
        ignored = ()
        if chunks[0] != chunks[1]:
            return False
        if not chunks[0]:
            return True


def _is_snapshot(database: Path, snapshot: Path) -> bool:
    """Compare the pages; the restore writes the counters in the header again."""
    with database.open("rb") as left, snapshot.open("rb") as right:
        return _equal(left, right, ignored=_REWRITTEN_HEADER)


def _copy(source, target: Path) -> None:
    source.seek(0)
    with target.open("wb") as copy:
        os.fchmod(copy.fileno(), 0o600)
        shutil.copyfileobj(source, copy, _CHUNK)
        copy.flush()
        os.fsync(copy.fileno())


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

    def run(self, *, apply: bool) -> None:
        job = self.job
        ready = job["phase"] == "recovery_ready"
        self.report(
            f"Job {job['job_id']}: {job['release']['version']} failed,"
            f" previous version {job['previous_version']}."
        )
        self.report(f"Live database: {self.live}")
        self.report(f"Job directory: {self.directory}")
        self.host.ensure_paths(recovering_database=True)
        files = self._look()
        self._describe(files)
        if not self.host.is_down():
            raise ValueError("the application service is listening. Stop it first")
        self.host.check_guard_owner(job)
        restore = self._must_restore()
        kept = self._keeps_newer_writes(files) if restore else False
        self._describe_plan(files, restore=restore, kept=kept, ready=ready)
        if not apply:
            self.report("Nothing was changed. Run the command again with --apply to do this.")
            return
        if not ready:
            self._save(phase="recovering", restore_database=restore)
            self.host.arm_recovery_guard(job)
            # The guard stops a start from now on; what started before is seen here.
            if not self.host.is_down():
                raise ValueError("the application service is listening. Stop it first")
            if restore:
                kept = self._restore()
            self.host.switch(Path(job["previous_release"]))
            self.host.check_prepared_recovery(job)
            self._save(phase="recovery_ready")
        self.host.release_recovery_guard(job)
        LOGGER.info("Recovery of server update %s is prepared", job["job_id"])
        if kept:
            self.report("The newer writes in the live database are kept.")
        self.report(
            "Done. Start the application service, check that it reports version"
            f" {job['previous_version']}, then run acknowledge-recovery."
        )

    def _save(self, **changes) -> None:
        self.job.update(changes)
        self.jobs.save(self.job)

    def _must_restore(self) -> bool:
        """The worker's rule, but an unrecorded decision is not taken for "no"."""
        current = self.host.current_release()
        candidate = Path(self.job["candidate"])
        previous = Path(self.job["previous_release"])
        if current not in (previous, candidate):
            raise ValueError("current points outside the failed deployment")
        if self.job["phase"] == "recovery_ready":
            self.host.check_prepared_recovery(self.job)
        elif current == candidate:
            return True
        if "restore_database" not in self.job:
            raise ValueError("it is not recorded whether the candidate used the database")
        return self.job["restore_database"]

    def _look(self) -> _Files:
        live = entry_mode(self.live) is not None
        displaced = entry_mode(self.displaced) is not None
        same = live and displaced and self.live.samefile(self.displaced)
        published = (
            live and displaced and not same and entry_mode(self.prepared) is None
        )
        in_place = live and (
            published
            or self.job["phase"] == "recovery_ready"
            or self.host.is_restored_file(self.job)
        )
        # Until then, the live files are the candidate's only while none of its
        # sidecars was displaced and no other main file has taken the live name.
        writes = _has_writes(self.live)
        moved = bool(_present(self.displaced, _WRITES))
        foreign = displaced and not in_place and (
            (live and not same) or (writes and (moved or not live))
        )
        return _Files(live, displaced, same, published, in_place, foreign)

    def _used(self) -> bool:
        return _has_writes(self.live) or not _is_snapshot(self.live, self.snapshot)

    def _keeps_newer_writes(self, files: _Files) -> bool:
        """Whether the restored database is in place and somebody wrote to it."""
        if "snapshot_digest" not in self.job:
            raise ValueError("the job has no verified snapshot")
        if file_digest(self.snapshot) != self.job["snapshot_digest"]:
            raise ValueError("the snapshot does not match its recorded digest")
        if not files.in_place or not self._used():
            return False
        if not self.host.is_restored_file(self.job):
            raise ValueError(
                "the live database is neither the snapshot nor the file that this"
                " job restored. Nothing is restored over it"
            )
        return True

    def _describe(self, files: _Files) -> None:
        if files.displaced and (
            not files.same or _has_writes(self.displaced) or files.in_place
        ):
            holder = self.displaced
        else:
            holder = self.live
        if files.in_place and not files.displaced and self.job.get("restore_database"):
            self.report("The displaced database with the candidate's writes is missing.")
        elif entry_mode(holder) is None:
            self.report("The candidate's database is missing: there is no live or displaced one.")
        else:
            self.report(f"The candidate's writes, if it made any, are in: {self._names(holder)}")
        if not files.live:
            self.report("There is no live database.")
        for kept in sorted(self.directory.glob("set-aside-*")) + sorted(
            self.directory.glob("unverified-restore-*")
        ):
            self.report(f"Kept by an earlier run: {kept}")

    def _describe_plan(self, files: _Files, *, restore: bool, kept: bool, ready: bool) -> None:
        if not restore:
            self.report("The candidate never ran on the database. The database stays as it is.")
        elif kept:
            self.report("The restored database is in place and was used. It stays as it is.")
        elif files.in_place:
            self.report("The restored database is in place and unchanged.")
        else:
            if files.foreign:
                self.report(f"Another program wrote to: {self._names(self.live)}")
                self.report(f"To do: move those files to {self._unused('set-aside')}.")
            if entry_mode(self.prepared) is not None and not self._prepared_is_good():
                self.report("To do: keep the unverified restore.sqlite3 and prepare a new one.")
            self.report("To do: put the verified snapshot in place of the live database.")
            self.report(f"The candidate's writes will then be in {self.displaced}, with its sidecars.")
        if not ready:
            self.report(f"To do: point current to {self.job['previous_release']}.")
        self.report("To do: remove recovery.pending if it is there. No service is started.")

    @staticmethod
    def _names(database: Path) -> str:
        return ", ".join(str(_sidecar(database, s)) for s in _present(database)) or "no file"

    def _prepared_is_good(self) -> bool:
        return _is_snapshot(self.prepared, self.snapshot)

    def _unused(self, name: str) -> Path:
        paths = (self.directory / f"{name}-{number}" for number in count(1))
        return next(path for path in paths if entry_mode(path) is None)

    def _restore(self) -> bool:
        files = self._look()
        if self._keeps_newer_writes(files):
            return True
        if not files.in_place:
            # A missing prepared database would make a foreign one look restored,
            # so there is a verified one before the live files change.
            self._prepare()
            if files.foreign:
                LOGGER.warning("Live database was written during the recovery; setting it aside")
                if files.same:
                    self._unshare()
                self._set_aside()
            elif files.same and not _has_writes(self.live):
                # The displaced set is complete. Without the second name of its
                # main file, no later writer can reach it.
                os.unlink(self.live)
                fsync_directory(self.live.parent)
        if files.published or not files.in_place:
            self.host.restore_recovery_snapshot(self.job)
        if self._used():
            raise ValueError("the live database changed during the restore. Run this again")
        return False

    def _prepare(self) -> None:
        if entry_mode(self.prepared) is None:
            self.host.prepare_restored_database(self.job, self.prepared)
        elif not self._prepared_is_good():
            fresh = self.directory / "restore.partial.sqlite3"
            if entry_mode(fresh) is not None:
                os.unlink(fresh)
            self.host.prepare_restored_database(self.job, fresh)
            os.link(self.prepared, self._unused("unverified-restore"))
            fsync_directory(self.directory)
            os.replace(fresh, self.prepared)
            fsync_directory(self.directory)

    def _unshare(self) -> None:
        """Give the live name a file of its own.

        It shares one with the candidate's set, which a later writer would damage.
        """
        partial = self.directory / "unshared.partial"
        with self.live.open("rb") as shared:
            _copy(shared, partial)
            with partial.open("rb") as copy:
                if not _equal(shared, copy):
                    raise ValueError(_BEING_WRITTEN)
        os.replace(partial, self.live)
        fsync_directory(self.live.parent)

    def _set_aside(self) -> None:
        """Copy the live set whole, then remove the live files.

        The set gets its name in one step, and never changes after that. A live
        file is removed only when the set has an equal copy, so what another
        program writes after a stop becomes a set of its own.
        """
        for aside in self.directory.glob("set-aside-*"):
            if stat.S_ISDIR(entry_mode(aside) or 0) and self._holds_the_live_files(aside):
                break
        else:
            partial = self.directory / "aside.partial"
            if entry_mode(partial) is not None:
                shutil.rmtree(partial)
            partial.mkdir(mode=0o700)
            for suffix in _present(self.live, ("", *_WRITES)):
                try:
                    source = _sidecar(self.live, suffix).open("rb")
                except FileNotFoundError:
                    raise ValueError(_BEING_WRITTEN) from None
                with source:
                    _copy(source, _sidecar(partial / _MAIN, suffix))
            fsync_directory(partial)
            if not self._holds_the_live_files(partial, exactly=True):
                raise ValueError(_BEING_WRITTEN)
            aside = self._unused("set-aside")
            os.rename(partial, aside)
            fsync_directory(self.directory)
        # The main file goes first: without it nobody can write to this set.
        for suffix in ("", *_WRITES):
            self._remove_live(suffix, aside)
        if _present(self.live, ("-shm",)):
            os.unlink(_sidecar(self.live, "-shm"))
        fsync_directory(self.live.parent)

    def _holds_the_live_files(self, aside: Path, *, exactly: bool = False) -> bool:
        suffixes = _present(self.live, ("", *_WRITES))
        saved = _present(aside / _MAIN, ("", *_WRITES))
        if not set(suffixes) <= set(saved) or (exactly and suffixes != saved):
            return False
        for suffix in suffixes:
            with (
                _sidecar(self.live, suffix).open("rb") as live,
                _sidecar(aside / _MAIN, suffix).open("rb") as copy,
            ):
                if not _equal(live, copy):
                    return False
        return True

    def _remove_live(self, suffix: str, aside: Path) -> None:
        path = _sidecar(self.live, suffix)
        if entry_mode(path) is None:
            return
        saved = _sidecar(aside / _MAIN, suffix)
        with path.open("rb") as live, saved.open("rb") as copy:
            if not _equal(live, copy):
                raise ValueError(_BEING_WRITTEN)
            os.unlink(path)
            # The open file still shows a write that came just before that.
            if not _equal(live, copy):
                late = next(
                    path
                    for path in (aside / f"late-{n}-{saved.name}" for n in count(1))
                    if entry_mode(path) is None
                )
                _copy(live, late)
                fsync_directory(aside)
                raise ValueError(
                    f"another program wrote to the live database. Its file is kept as {late}"
                )
