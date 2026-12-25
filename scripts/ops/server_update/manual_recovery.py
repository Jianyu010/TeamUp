"""Finish a failed recovery at an operator's request, with the worker's own operations."""

import logging
import os
from collections.abc import Callable
from dataclasses import dataclass
from itertools import count
from pathlib import Path

from scripts.ops.snapshot_sqlite import entry_mode

from .host import file_digest, fsync_directory
from .worker import Worker

LOGGER = logging.getLogger(__name__)
SIDECARS = ("-wal", "-journal", "-shm")
_CHUNK = 1024 * 1024
# The file change counter, and the counter and library version of the last write.
_REWRITTEN_HEADER = (slice(24, 28), slice(92, 100))


@dataclass(frozen=True)
class _Files:
    """What the live location and the job directory hold; every look has succeeded."""

    live: bool
    displaced: bool
    same: bool
    published: bool
    foreign: bool


def _sidecar(database: Path, suffix: str) -> Path:
    return Path(f"{database}{suffix}")


def _present(database: Path) -> list[Path]:
    paths = [_sidecar(database, suffix) for suffix in ("", *SIDECARS)]
    return [path for path in paths if entry_mode(path) is not None]


def _has_writes(database: Path) -> bool:
    """Whether a WAL or a journal holds something that is not in the main file."""
    return any(
        entry_mode(path) is not None and path.lstat().st_size > 0
        for path in (_sidecar(database, "-wal"), _sidecar(database, "-journal"))
    )


def _is_snapshot(database: Path, snapshot: Path) -> bool:
    """Compare the pages; the restore writes the counters in the header again."""
    with database.open("rb") as left, snapshot.open("rb") as right:
        first = True
        while True:
            chunks = [bytearray(left.read(_CHUNK)), bytearray(right.read(_CHUNK))]
            if first:
                for chunk in chunks:
                    for field in _REWRITTEN_HEADER:
                        chunk[field] = bytes(len(chunk[field]))
                first = False
            if chunks[0] != chunks[1]:
                return False
            if not chunks[0]:
                return True


class ManualRecovery:
    """Must be used under the worker lock."""

    def __init__(self, worker: Worker, report: Callable[[str], None] = print):
        self.jobs = worker.jobs
        self.host = worker.host
        self.report = report
        job = self.jobs.load()
        if job is None or job["state"] != "rollback_failed":
            raise ValueError("the latest deployment is not in rollback_failed")
        if job.get("operator_recovered", False):
            raise ValueError("the recovery of the latest deployment is acknowledged")
        self.job = job
        self.live = worker.config.database
        self.directory = worker.config.state_dir / job["job_id"]
        self.snapshot = self.directory / "quiesced.sqlite3"
        self.prepared = self.directory / "restore.sqlite3"
        self.displaced = self.directory / "displaced.sqlite3"

    def run(self, *, apply: bool) -> None:
        ready = self.job["phase"] == "recovery_ready"
        self._require_down()
        self.host.ensure_paths(recovering_database=True)
        self.host.check_guard_owner(self.job)
        restore = self._must_restore()
        files = self._check(restore)
        self._describe(files, restore=restore, ready=ready)
        if not apply:
            self.report("Nothing was changed. Run the command again with --apply to do this.")
            return
        if not ready:
            self._save(phase="recovering", restore_database=restore)
            self.host.arm_recovery_guard(self.job)
            # The guard stops a start from now on; what started before is seen here.
            self._require_down()
            if restore:
                if self._check(restore).foreign:
                    self._set_aside()
                self.host.restore_recovery_snapshot(self.job)
                if self._used_after_restore():
                    raise ValueError("the live database changed during the restore")
            self.host.switch(Path(self.job["previous_release"]))
            self.host.check_prepared_recovery(self.job)
            self._save(phase="recovery_ready")
        self.host.release_recovery_guard(self.job)
        LOGGER.info("Recovery of server update %s is prepared", self.job["job_id"])
        self.report(
            "Done. Start the application service, check that it reports version"
            f" {self.job['previous_version']}, then run acknowledge-recovery."
        )

    def _save(self, **changes) -> None:
        self.job.update(changes)
        self.jobs.save(self.job)

    def _require_down(self) -> None:
        if not self.host.is_down():
            raise ValueError("the application service is listening. Stop it first")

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

    def _check(self, restore: bool) -> _Files:
        """Look at everything, and refuse before the first change."""
        files = self._look()
        if not restore:
            return files
        if file_digest(self.snapshot) != self.job["snapshot_digest"]:
            raise ValueError("the snapshot does not match its recorded digest")
        if self.job["phase"] == "recovery_ready" or files.published:
            if self._used_after_restore():
                raise ValueError(
                    "the restored database was used after the restore."
                    " Its newer writes are kept, and nothing is restored"
                )
        elif entry_mode(self.prepared) is not None and not _is_snapshot(
            self.prepared, self.snapshot
        ):
            raise ValueError("the prepared database is not the verified snapshot")
        return files

    def _look(self) -> _Files:
        live = entry_mode(self.live) is not None
        displaced = entry_mode(self.displaced) is not None
        prepared = entry_mode(self.prepared) is not None
        same = live and displaced and self.live.samefile(self.displaced)
        published = live and displaced and not same and not prepared
        moved = any(
            entry_mode(_sidecar(self.displaced, suffix)) is not None
            for suffix in ("-wal", "-journal")
        )
        replaced = live and displaced and not same
        foreign = not published and (replaced or (moved and _has_writes(self.live)))
        return _Files(live, displaced, same, published, foreign)

    def _used_after_restore(self) -> bool:
        return _has_writes(self.live) or not _is_snapshot(self.live, self.snapshot)

    def _describe(self, files: _Files, *, restore: bool, ready: bool) -> None:
        job = self.job
        self.report(
            f"Job {job['job_id']}: {job['release']['version']} failed,"
            f" previous version {job['previous_version']}."
        )
        if not restore:
            self.report("The candidate never ran on the database. The database stays as it is.")
        elif ready or files.published:
            self.report("The restored database is in place and unchanged.")
            self.report(f"The candidate's writes are in: {self._names(self.displaced)}")
        else:
            # One file under two names: its sidecars may not have moved yet.
            moved = files.displaced and (not files.same or _has_writes(self.displaced))
            writes = self.displaced if moved else self.live
            self.report(f"The candidate's writes are in: {self._names(writes)}")
            if files.foreign:
                self.report(f"Another program wrote to: {self._names(self.live)}")
                self.report(f"To do: set those files aside as {self._aside()} with its sidecars.")
            if not files.live:
                self.report("There is no live database.")
            self.report(f"To do: restore the verified snapshot to {self.live}.")
            self.report(f"The candidate's writes will then be in {self.displaced}, with its sidecars.")
        if not ready:
            self.report(f"To do: point current to {job['previous_release']}.")
        self.report("To do: remove recovery.pending if it is there. No service is started.")

    @staticmethod
    def _names(database: Path) -> str:
        return ", ".join(map(str, _present(database))) or "no file"

    def _aside(self) -> Path:
        """A set that an interrupted run began for these files, or an unused name."""
        live = _present(self.live)
        last = None
        for number in count(1):
            aside = self.directory / f"set-aside-{number}.sqlite3"
            if not _present(aside):
                break
            last = aside
        if last is not None and entry_mode(last) is not None and self.live in live:
            free = all(
                entry_mode(_sidecar(last, suffix)) is None
                for suffix in SIDECARS
                if _sidecar(self.live, suffix) in live
            )
            if free and last.samefile(self.live):
                return last
        return aside

    def _set_aside(self) -> None:
        """Keep a set that another program wrote to, whole and under its own name.

        The main file gets its second name first and loses the live one last, so
        that a stop in between leaves a state that the next run recognises.
        """
        live = _present(self.live)
        aside = self._aside()
        LOGGER.warning("Live database was written during the recovery; setting it aside")
        linked = entry_mode(aside) is not None
        shared = (
            self.live in live
            and entry_mode(self.displaced) is not None
            and self.live.samefile(self.displaced)
        )
        if self.live in live and not linked:
            os.link(self.live, aside)
            fsync_directory(self.directory)
        for suffix in SIDECARS:
            source = _sidecar(self.live, suffix)
            if source in live:
                os.replace(source, _sidecar(aside, suffix))
        fsync_directory(self.directory)
        fsync_directory(self.live.parent)
        if self.live in live and not shared:
            os.unlink(self.live)
            fsync_directory(self.live.parent)
