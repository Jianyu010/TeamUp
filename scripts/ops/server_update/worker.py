"""Durable deployment jobs and the worker's local Unix socket interface."""

import fcntl
import json
import logging
import os
import platform
import socket
import socketserver
import sqlite3
import stat
import subprocess
import tarfile
import threading
import uuid
from collections.abc import Callable
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import sleep

from scripts.ops.snapshot_sqlite import entry_mode

from . import artifact, reconciliation
from .host import Host, HostFailure, UpdateConfig
from .split_sets import describe_split, split_sets

LOGGER = logging.getLogger(__name__)
TERMINAL = {"completed", "failed", "rolled_back", "rollback_failed"}
PUBLIC_FIELDS = (
    "job_id",
    "state",
    "release",
    "previous_version",
    "observed_version",
    "failure",
)
MAX_REQUEST_BYTES = 4096


def _uuid4(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        parsed = uuid.UUID(value)
    except ValueError:
        return False
    return parsed.version == 4 and str(parsed) == value


@contextmanager
def worker_lock(state_dir: Path, *, create: bool = True):
    path = state_dir / "worker.lock"
    if not create and entry_mode(path) is None:
        yield  # no worker ever ran here
        return
    with path.open("a" if create else "r") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("another worker owns the deployment state") from None
        yield


class Jobs:
    def __init__(self, state_dir: Path, *, create: bool = True):
        self._database = state_dir / "jobs.sqlite3"
        if not create:
            return
        with closing(sqlite3.connect(self._database)) as connection, connection:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS jobs("
                "sequence INTEGER PRIMARY KEY, job_id TEXT NOT NULL UNIQUE, details TEXT NOT NULL)"
            )

    def load(self, job_id: str | None = None) -> dict | None:
        with closing(sqlite3.connect(self._database)) as connection:
            if job_id is None:
                row = connection.execute(
                    "SELECT details FROM jobs ORDER BY sequence DESC LIMIT 1"
                ).fetchone()
            else:
                row = connection.execute(
                    "SELECT details FROM jobs WHERE job_id = ?", (job_id,)
                ).fetchone()
        return json.loads(row[0]) if row else None

    def save(self, job: dict) -> None:
        with closing(sqlite3.connect(self._database)) as connection, connection:
            connection.execute(
                "INSERT INTO jobs(job_id, details) VALUES (?, ?)"
                " ON CONFLICT(job_id) DO UPDATE SET details = excluded.details",
                (job["job_id"], json.dumps(job)),
            )


def _receipt(job: dict | None) -> dict:
    return {
        "job": {field: job[field] for field in PUBLIC_FIELDS}
        if job is not None
        else None
    }


def _error(code: str) -> dict:
    return {"error": code}


def _blocked(job: dict) -> bool:
    return (
        job["state"] not in TERMINAL
        or job.get("pending_notice", False)
        or (
            job["state"] == "rollback_failed"
            and not job.get("operator_recovered", False)
        )
    )


def _version_order(version: str) -> tuple:
    base, development, build = version.partition(".dev")
    return (
        tuple(int(part) for part in base.split(".")),
        not development,
        int(build or 0),
    )


def wait_for_notice(starts_at: str) -> None:
    while (
        remaining := (
            datetime.fromisoformat(starts_at) - datetime.now(UTC)
        ).total_seconds()
    ) > 0:
        sleep(min(remaining, 2))


class Worker:
    def __init__(self, config: UpdateConfig, *, architecture: str | None = None):
        self.config = config
        self.host = Host(config)
        self.architecture = architecture or {"aarch64": "arm64", "amd64": "x86_64"}.get(
            platform.machine().lower(), platform.machine().lower()
        )
        if self.architecture not in artifact.ARCHITECTURES:
            raise ValueError("unsupported Server host architecture")
        self.jobs = Jobs(config.state_dir)
        self.changed = threading.Event()
        self._submissions = threading.Lock()

    def catalog(self) -> list[dict]:
        return artifact.read_catalog(self.config.catalog, self.architecture)

    def request(self, request: object) -> dict:
        if not isinstance(request, dict):
            return _error("bad_request")
        fields = set(request)
        operation = request.get("operation")
        try:
            if operation == "catalog" and fields == {"operation"}:
                return {"releases": self.catalog()}
            if operation == "status" and fields in (
                {"operation"},
                {"operation", "job_id"},
            ):
                job_id = request.get("job_id")
                if "job_id" in request and not _uuid4(job_id):
                    return _error("bad_request")
                job = self.jobs.load(job_id)
                return (
                    _error("not_found")
                    if job_id is not None and job is None
                    else _receipt(job)
                )
            if operation == "submit" and fields == {
                "operation",
                "job_id",
                "release",
                "expected_version",
            }:
                if (
                    not _uuid4(request["job_id"])
                    or not artifact.valid_identity(request["release"])
                    or not artifact.valid(artifact.VERSION, request["expected_version"])
                ):
                    return _error("bad_request")
                return self._submit(request)
        except (OSError, ValueError, sqlite3.Error, KeyError, TypeError) as exc:
            LOGGER.warning("Worker request failed: %s", type(exc).__name__)
            return _error("unavailable")
        return _error("bad_request")

    def _existing_submission(self, request: dict) -> dict | None:
        existing = self.jobs.load(request["job_id"])
        if existing is None:
            return None
        if (
            existing["release"] == request["release"]
            and existing["previous_version"] == request["expected_version"]
        ):
            return _receipt(existing)
        return _error("job_conflict")

    def _submit(self, request: dict) -> dict:
        job_id = request["job_id"]
        release = request["release"]
        expected_version = request["expected_version"]
        existing = self._existing_submission(request)
        if existing is not None:
            return existing
        with self._submissions:
            existing = self._existing_submission(request)
            if existing is not None:
                return existing
            latest = self.jobs.load()
            if latest is not None and _blocked(latest):
                return _error("busy")
            if _version_order(release["version"]) <= _version_order(expected_version):
                return _error("unknown_target")
            asset = next(
                (
                    record
                    for record in self.catalog()
                    if artifact.identity(record) == release
                ),
                None,
            )
            if asset is None:
                return _error("unknown_target")
            running_version = self.host.version()
            if running_version is None:
                return _error("unavailable")
            if running_version != expected_version:
                return _error("stale_version")
            job = {
                "job_id": job_id,
                "release": release,
                "asset": asset,
                "previous_version": expected_version,
                "observed_version": running_version,
                "state": "queued",
                "failure": None,
            }
            self.jobs.save(job)
            self.changed.set()
            return _receipt(job)

    def run(self) -> None:
        while True:
            self.changed.clear()
            self.run_pending()
            self.changed.wait(2)

    def run_pending(self) -> None:
        job = self.jobs.load()
        if job is None:
            return
        if job["state"] in TERMINAL:
            self._finish_notice(job)
        elif job["state"] == "restarting":
            self._reconcile(job)
        else:
            self._deploy(job)

    def _save(self, job: dict, **changes) -> None:
        job.update(changes)
        self.jobs.save(job)

    def _deploy(self, job: dict) -> None:
        stage = "stage_failed"
        try:
            if job["state"] in {"queued", "staging"}:
                self.host.ensure_recovery_filesystem()
                self._check_prior_version(job)
                prior = self.host.current_release()
                self._save(job, state="staging", previous_release=str(prior))
                self.host.find_ledger(job)
                candidate = self.host.stage(job)
                start = datetime.now(UTC) + timedelta(
                    seconds=self.config.notice_lead_seconds + 2
                )
                end = start + timedelta(seconds=self.config.notice_window_seconds)
                self._save(
                    job,
                    state="planned",
                    candidate=str(candidate),
                    starts_at=start.isoformat(),
                    ends_at=end.isoformat(),
                )

            stage = "notice_failed"
            if not job.get("notice_lead_approved", False):
                self._save(job, announcement_attempted=True)
                try:
                    self.host.announce(job)
                except HostFailure as exc:
                    if not isinstance(exc.__cause__, subprocess.TimeoutExpired):
                        raise
                    # The first invocation may have committed before its reply timed out.
                    self.host.announce(job)
                if datetime.fromisoformat(job["starts_at"]) - datetime.now(
                    UTC
                ) < timedelta(seconds=self.config.notice_lead_seconds):
                    raise HostFailure("notice_failed")
                self._save(job, notice_lead_approved=True)
            wait_for_notice(job["starts_at"])
            if datetime.now(UTC) >= datetime.fromisoformat(job["ends_at"]):
                raise HostFailure("notice_failed")
            self._check_prior_version(job)
            if self.host.current_release() != Path(job["previous_release"]):
                raise HostFailure("stale_version")

            ledger = self.host.find_ledger(job)
            stage = "release_record_failed"
            self.host.prepare_release_metadata(job)
            if datetime.now(UTC) >= datetime.fromisoformat(job["ends_at"]):
                raise HostFailure("notice_failed")
            self._save(job, state="restarting", phase="stopping", ledger=ledger)
            stage = "service_stop_failed"
            self._control(job, "stop")
            stage = "snapshot_failed"
            digest = self.host.take_recovery_snapshot(job)
            self._save(job, phase="switching", snapshot_digest=digest)
            stage = "switch_failed"
            self.host.switch(Path(job["candidate"]))
            stage = "service_start_failed"
            self._control(job, "start")
            stage = "health_failed"
            self._remember_ledgers(job, self.host.candidate_ledgers())
            self.host.verify(job["release"]["version"])
        except (
            OSError,
            ValueError,
            EOFError,
            sqlite3.Error,
            tarfile.TarError,
            HostFailure,
        ) as exc:
            code = exc.code if isinstance(exc, HostFailure) else stage
            LOGGER.warning(
                "Server update %s failed at %s: %s",
                job["job_id"],
                code,
                type(exc).__name__,
            )
            if job["state"] == "restarting":
                self._reconcile(job, failure=code)
            else:
                self._terminal(job, "failed", code)
        else:
            self._terminal(job, "completed")

    def _check_prior_version(self, job: dict) -> None:
        previous = job["previous_version"]
        if self.host.version() != previous:
            raise HostFailure("stale_version")
        if _version_order(job["release"]["version"]) <= _version_order(previous):
            raise HostFailure("unknown_target")

    def _reconcile(self, job: dict, failure: str = "interrupted") -> None:
        candidate = Path(job["candidate"])
        previous = Path(job["previous_release"])
        try:
            # A surviving healthy candidate may have been started before a worker crash.
            current = self.host.current_release()
            if (
                failure == "interrupted"
                and job["phase"] == "switching"
                and current == candidate
                and self.host.version() == job["release"]["version"]
            ):
                self._terminal(job, "completed")
                return
            # The candidate may use another ledger than the release before it. Nothing
            # shows that any more once it is stopped.
            self._remember_ledgers(
                job, self.host.ledgers_in_use(job, candidate=current == candidate)
            )
            if job["phase"] != "recovery_ready" or not self._is_reconciled(job):
                if current not in (previous, candidate):
                    raise ValueError("current moved outside the interrupted job")
                restore = current == candidate or job.get("restore_database", False)
                self._save(
                    job,
                    # It says that the restored database was in place already.
                    phase="recovery_ready" if job["phase"] == "recovery_ready" else "recovering",
                    restore_database=restore,
                    failure=job["failure"] or failure,
                )
                self.host.arm_recovery_guard(job)
                self._control(job, "stop")
                self._remember_ledgers(job, set())  # what it decided until it was stopped
                if restore:
                    self.host.restore_recovery_snapshot(job)
                self.host.switch(previous)
                self.host.check_prepared_recovery(job)
                self._save(job, phase="recovery_ready")
                if not self._is_reconciled(job):
                    raise ValueError("the reconciliation ledger changed since it was replayed")
            self.host.release_recovery_guard(job)
            self._control(job, "start")
            self.host.verify(job["previous_version"])
        except (
            OSError,
            ValueError,
            EOFError,
            sqlite3.Error,
            tarfile.TarError,
            HostFailure,
        ) as exc:
            LOGGER.error(
                "Server update %s recovery failed: %s",
                job["job_id"],
                type(exc).__name__,
            )
            if isinstance(exc, reconciliation.Shortened):
                LOGGER.error("%s, then use restore-by-hand", exc)
            if isinstance(exc, reconciliation.Undecided):
                LOGGER.error("%s Use restore-by-hand with --ledger or --no-ledger", exc)
            self._terminal(job, "rollback_failed", job["failure"] or failure)
        else:
            self._terminal(job, "rolled_back", job["failure"])

    def _remember_ledgers(self, job: dict, ledgers: set[Path | None]) -> None:
        seen = list(job.get("ledgers_seen", []))
        paths = {entry["path"] for entry in seen}
        new = [entry for path in ledgers if (entry := reconciliation.describe(path))["path"] not in paths]
        seen = [reconciliation.refresh(entry) for entry in seen] + new
        changes = {"ledgers_seen": seen} if seen else {}
        if "ledger" in job:
            changes["ledger"] = reconciliation.refresh(job["ledger"])
        if any(job.get(key) != value for key, value in changes.items()):
            self._save(job, **changes)

    def _is_reconciled(self, job: dict) -> bool:
        """Whether the previous release may start on the database that is in place."""
        if not job.get("restore_database", False):
            return True
        # Without the guard it may have started already, and added its own decisions.
        started = entry_mode(self.host.recovery_guard) is None
        try:
            ledger = reconciliation.to_replay(job)
            return ledger is None or self.host.is_reconciled(job, ledger, grown=started)
        except ValueError:
            return False  # the recovery refuses it, after it has armed the guard

    def _control(self, job: dict, action: str) -> None:
        """Stop or start the service, and remember a command that was given up."""
        try:
            self.host.stop() if action == "stop" else self.host.start()
        except HostFailure as exc:
            timed_out = job.get("timed_out", [])
            if isinstance(exc.__cause__, subprocess.TimeoutExpired) and action not in timed_out:
                self._save(job, timed_out=[*timed_out, action])
            raise

    def _terminal(self, job: dict, state: str, failure: str | None = None) -> None:
        if state == "completed":
            observed_version = job["release"]["version"]
        elif state == "rolled_back":
            observed_version = job["previous_version"]
        else:
            observed_version = self.host.version()
        self._save(
            job,
            state=state,
            failure=failure,
            observed_version=observed_version,
            pending_notice=job.get("announcement_attempted", False)
            or job.get("announced", False),
        )
        if job.get("timed_out"):
            LOGGER.warning(
                "Server update %s ended as %s, but the service command timed out (%s) and can"
                " still take effect. Check that the Server is still running",
                job["job_id"], state, ", ".join(job["timed_out"]),
            )
        self._finish_notice(job)

    def _finish_notice(self, job: dict) -> None:
        if not job.get("pending_notice", False):
            return
        outcome = (
            job["state"] if job["state"] in {"completed", "rolled_back"} else "failed"
        )
        try:
            self.host.finish(job, outcome)
        except HostFailure:
            LOGGER.warning(
                "Maintenance notice for %s still needs the terminal outcome",
                job["job_id"],
            )
        else:
            self._save(job, pending_notice=False)

    def acknowledge_recovery(
        self, *, files_checked: bool = False, report: Callable[[str], None] = print
    ) -> None:
        job = self.jobs.load()
        if (
            job is None
            or job["state"] != "rollback_failed"
            or self.host.current_release() != Path(job["previous_release"])
            or self.host.version() != job["previous_version"]
        ):
            raise ValueError("the previous Server release has not been recovered")
        directory = self.config.state_dir / job["job_id"]
        restored = self.host.has_restored_database(job)
        # Somebody else may have put this database beside sidecars of the candidate.
        known = restored or job.get("restore_database") is False
        split = split_sets(directory, self.config.database, restored=restored, live_known=known)
        if split.alone and not files_checked:
            describe_split(split, directory, self.config.database, report)
            raise ValueError(
                "there are database files not known to be with their main file. The recovery is not"
                " acknowledged. After the check, run this again with --files-checked"
            )
        self._save(job, operator_recovered=True)


class _Handler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        self.request.settimeout(10)
        try:
            request = self.rfile.readline(MAX_REQUEST_BYTES + 1)
            if len(request) > MAX_REQUEST_BYTES or not request.endswith(b"\n"):
                result = _error("bad_request")
            else:
                try:
                    message = json.loads(request.decode("utf-8"))
                except (UnicodeError, ValueError, RecursionError):
                    result = _error("bad_request")
                else:
                    result = self.server.worker.request(message)
            self.wfile.write(json.dumps(result, separators=(",", ":")).encode() + b"\n")
        except OSError:
            return


class Server(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True

    def __init__(self, address: Path, worker: Worker):
        self.worker = worker
        if os.path.lexists(address):
            metadata = address.lstat()
            if not stat.S_ISSOCK(metadata.st_mode) or metadata.st_uid != os.geteuid():
                raise ValueError("socket path is occupied by an unrelated file")
            with socket.socket(socket.AF_UNIX) as probe:
                probe.settimeout(0.5)
                try:
                    probe.connect(str(address))
                except ConnectionRefusedError:
                    address.unlink()
                else:
                    raise ValueError(
                        "another deployment worker is listening on the socket"
                    )
        super().__init__(str(address), _Handler)
        self._address = address
        os.chmod(address, 0o600)

    def server_close(self) -> None:
        super().server_close()
        address = getattr(self, "_address", None)
        if address is not None:
            address.unlink(missing_ok=True)
