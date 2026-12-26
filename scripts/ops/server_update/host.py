"""Stage, operate and recover an operator-configured Server installation."""

import hashlib
import ipaddress
import json
import logging
import os
import shutil
import socket
import stat
import subprocess
import sys
from dataclasses import dataclass, fields
from http.client import HTTPException
from itertools import count
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, build_opener

from scripts.ops.snapshot_sqlite import entry_mode, snapshot_database

from . import artifact, reconciliation

LOGGER = logging.getLogger(__name__)
_RESTORE_BACKUP = Path(__file__).resolve().parents[1] / "restore_backup.py"
RESTORED_FILE = "restored-file"
FRESH = "restore.partial.sqlite3"
NO_LEDGER = "none"
MAIN = "database.sqlite3"  # the name of a main file in a set-aside directory
TAKEN = "taken.partial"
_DISPLACED_NOTHING = "displaced-nothing"
_STARTED = "reconciliation.started"
_CHUNK = 1024 * 1024
_KILL_SECONDS = 5
# The file change counter, and the counter and library version of the last write.
_REWRITTEN_HEADER = (slice(24, 28), slice(92, 100))
_STAGING_ENVIRONMENT = {"PATH": os.defpath}


class HostFailure(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _absolute(value: object) -> bool:
    return isinstance(value, str) and Path(value).is_absolute()


def check_private(directory: Path) -> None:
    metadata = directory.stat()
    if (
        not stat.S_ISDIR(metadata.st_mode)
        or metadata.st_uid != os.geteuid()
        or metadata.st_mode & 0o077
    ):
        raise ValueError(f"Expected a private, worker-owned directory: {directory}")


@dataclass(frozen=True)
class UpdateConfig:
    socket: Path
    state_dir: Path
    install_root: Path
    database: Path
    health_url: str
    python: str
    uv: str
    catalog: str
    start_command: tuple[str, ...]
    stop_command: tuple[str, ...]
    notice_command: tuple[str, ...]
    artifact_dir: Path | None = None
    reconciliation_ledger: str | None = None
    smoke_args: tuple[str, ...] = ()
    notice_lead_seconds: int = 30
    notice_window_seconds: int = 900
    health_timeout_seconds: int = 20
    command_timeout_seconds: int = 120

    @classmethod
    def read(cls, filename: Path) -> "UpdateConfig":
        raw = json.loads(filename.read_text())
        if not isinstance(raw, dict) or set(raw) - {item.name for item in fields(cls)}:
            raise ValueError("invalid worker configuration fields")
        for key in ("socket", "state_dir", "install_root", "database", "python", "uv"):
            if not _absolute(raw.get(key)):
                raise ValueError(f"{key} requires an absolute path")
        for key in ("socket", "state_dir", "install_root", "database", "artifact_dir"):
            if key == "artifact_dir" and key not in raw:
                continue
            if not _absolute(raw.get(key)):
                raise ValueError(f"{key} requires an absolute path")
            raw[key] = Path(raw[key])
        ledger = raw.get("reconciliation_ledger")
        if ledger not in (None, NO_LEDGER) and not _absolute(ledger):
            raise ValueError('reconciliation_ledger requires an absolute path or "none"')
        for key in ("start_command", "stop_command", "notice_command", "smoke_args"):
            if key == "smoke_args" and key not in raw:
                continue
            argv = raw.get(key)
            if (
                not isinstance(argv, list)
                or any(not isinstance(arg, str) or "\0" in arg for arg in argv)
                or (key != "smoke_args" and (not argv or not _absolute(argv[0])))
            ):
                raise ValueError(f"{key} requires a fixed argument list")
            raw[key] = tuple(argv)
        if any(
            len(name := arg.partition("=")[0]) > 2 and "--reconciliation-ledger".startswith(name)
            for arg in raw.get("smoke_args", ())
        ):
            # The smoke check runs on a disposable copy and must not write decisions.
            raise ValueError("smoke_args must not name the reconciliation ledger")
        if raw.get("catalog") != artifact.FEED_URL and not _absolute(
            raw.get("catalog")
        ):
            raise ValueError(
                "catalog must be the official feed URL or an absolute local file"
            )
        config = cls(**raw)
        _health_address(config.health_url)
        for key, minimum, maximum in (
            ("notice_lead_seconds", 6, 3600),
            ("notice_window_seconds", 30, 3600),
            ("health_timeout_seconds", 1, 300),
            ("command_timeout_seconds", 1, 1800),
        ):
            value = getattr(config, key)
            if type(value) is not int or not minimum <= value <= maximum:
                raise ValueError(
                    f"{key} requires an integer between {minimum} and {maximum}"
                )
        return config


def _health_address(url: str) -> tuple[str, int]:
    address = urlsplit(url)
    if (
        address.scheme not in {"http", "https"}
        or not address.hostname
        or not ipaddress.ip_address(address.hostname).is_loopback
        or address.username is not None
        or address.path != "/v1/version"
        or address.query
        or address.fragment
    ):
        raise ValueError("health_url requires a loopback /v1/version endpoint")
    return address.hostname, address.port or (443 if address.scheme == "https" else 80)


def fsync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _end(process: subprocess.Popen) -> None:
    """Kill a command, but never wait for it without a limit.

    ``subprocess.run`` would: sudo runs as root, so this worker may not kill it.
    """
    try:
        process.kill()
    except PermissionError:
        LOGGER.warning("Process %s belongs to another user and goes on", process.pid)
    try:
        process.wait(timeout=_KILL_SECONDS)
    except subprocess.TimeoutExpired:
        LOGGER.warning("Process %s has not ended", process.pid)
    if process.stdout is not None:
        process.stdout.close()


def file_digest(filename: Path) -> str:
    with filename.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise HTTPError(
            req.full_url, code, "Unexpected Server version redirect", headers, fp
        )


def _version(url: str) -> str | None:
    try:
        with build_opener(ProxyHandler({}), _NoRedirect()).open(
            url, timeout=1
        ) as response:
            if response.status != 200:
                return None
            data = json.loads(response.read(4096))
        version = data.get("version") if isinstance(data, dict) else None
        return version if artifact.valid(artifact.VERSION, version) else None
    except (OSError, ValueError, HTTPException):
        return None


def _wait_for_version(url: str, expected: str, timeout: int, process=None) -> None:
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        if process is not None and process.poll() is not None:
            break
        if _version(url) == expected:
            return
        sleep(0.15)
    raise HostFailure("health_failed")


_SET = ("", "-wal", "-journal")
LOOKS = 3  # until two of them after a preparation find the same
LOOK_AGAIN_SECONDS = 0.5


@dataclass(frozen=True)
class _Sets:
    """What a restore found, and the changes that follow from it."""

    live: bool
    linked: bool
    published: bool
    stale: bool
    together: bool
    changes: tuple[tuple, ...]
    files: tuple[tuple[int, int, int] | None, ...]


def _state(path: Path) -> tuple[int, int, int] | None:
    if entry_mode(path) is None:
        return None
    entry = path.lstat()
    return entry.st_ino, entry.st_size, entry.st_mtime_ns  # a new link changes none of them


class Host:
    def __init__(self, config: UpdateConfig):
        self.config = config
        self.releases = config.install_root / "releases"
        self.current = config.install_root / "current"
        self.recovery_guard = config.state_dir / "recovery.pending"
        self.health_address = _health_address(config.health_url)

    def ensure_paths(self, *, recovering_database: bool = False) -> None:
        check_private(self.config.state_dir)
        check_private(self.config.socket.parent)
        mode = entry_mode(self.config.database)
        if mode is None:
            valid = recovering_database
        else:
            valid = stat.S_ISREG(mode)
        if not valid:
            raise ValueError("database must be an existing regular file")
        self.ensure_recovery_filesystem()

    def ensure_recovery_filesystem(self) -> None:
        if (
            self.config.database.parent.stat().st_dev
            != self.config.state_dir.stat().st_dev
        ):
            raise ValueError(
                "worker state and the live database must share a filesystem"
            )

    def current_release(self) -> Path:
        release = self.current.resolve(strict=True)
        if (
            not self.current.is_symlink()
            or release.parent != self.releases.resolve()
            or not release.is_dir()
        ):
            raise ValueError("current must point to a release directory")
        return release

    def switch(self, release: Path) -> None:
        if not release.is_dir() or release.resolve().parent != self.releases.resolve():
            raise ValueError("attempted to select a release outside the installation")
        _publish_symlink(self.current, release)

    def version(self) -> str | None:
        return _version(self.config.health_url)

    def verify(self, version: str) -> None:
        _wait_for_version(
            self.config.health_url, version, self.config.health_timeout_seconds
        )

    def _run(self, command, *, code: str, output: bool = False, env=None):
        limit = self.config.command_timeout_seconds
        try:
            process = subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE if output else None,
                text=True,
                env=env,
            )
            try:
                stdout, _ = process.communicate(timeout=limit)
            except BaseException:
                _end(process)
                raise
            if process.returncode:
                raise subprocess.CalledProcessError(process.returncode, command)
            return subprocess.CompletedProcess(command, 0, stdout)
        except subprocess.TimeoutExpired as exc:
            LOGGER.error("Host command for %s did not end within %s seconds", code, limit)
            raise HostFailure(code) from exc
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            LOGGER.warning("Host command for %s failed: %s", code, type(exc).__name__)
            raise HostFailure(code) from exc

    def is_down(self) -> bool:
        try:
            with socket.create_connection(self.health_address, timeout=0.5):
                return False
        except ConnectionRefusedError:
            return True

    def stop(self) -> None:
        self._run(self.config.stop_command, code="service_stop_failed")
        if not self.is_down():
            raise HostFailure("service_stop_failed")

    def start(self) -> None:
        self._run(self.config.start_command, code="service_start_failed")

    def stage(self, job: dict) -> Path:
        config = self.config
        asset = job["asset"]
        release = self.releases.resolve() / f"{asset['commit'][:12]}-{job['job_id']}"
        env = _STAGING_ENVIRONMENT
        runtime = self._run(
            [
                config.python,
                "-I",
                "-c",
                "import platform; assert platform.python_implementation() == 'CPython'; print('.'.join(platform.python_version_tuple()[:2]))",
            ],
            code="stage_failed",
            output=True,
            env=env,
        ).stdout.strip()
        job_dir = config.state_dir / job["job_id"]
        job_dir.mkdir(mode=0o700, exist_ok=True)
        with TemporaryDirectory(prefix="staging-", dir=job_dir) as directory:
            staging = Path(directory)
            wheel = artifact.verify_and_unpack(
                asset, config.artifact_dir, staging, runtime
            )
            if entry_mode(release) is not None:
                if release.resolve() == self.current_release():
                    raise HostFailure("stage_failed")
                # A retry re-installs from the verified artifact after an interrupted stage.
                shutil.rmtree(release)
            release.mkdir()
            try:
                venv = release / ".venv"
                self._run(
                    [
                        config.uv,
                        "venv",
                        "--offline",
                        "--no-config",
                        "--no-cache",
                        "--no-python-downloads",
                        "--python",
                        config.python,
                        venv,
                    ],
                    code="stage_failed",
                    env=env,
                )
                self._run(
                    [
                        config.uv,
                        "pip",
                        "install",
                        "--offline",
                        "--no-config",
                        "--no-cache",
                        "--no-index",
                        "--no-python-downloads",
                        "--no-deps",
                        "--only-binary",
                        ":all:",
                        "--link-mode",
                        "copy",
                        "--python",
                        venv / "bin/python",
                        *sorted(wheel.parent.glob("*.whl")),
                    ],
                    code="stage_failed",
                    env=env,
                )
                self._run(
                    [
                        config.uv,
                        "pip",
                        "check",
                        "--offline",
                        "--no-config",
                        "--no-cache",
                        "--no-python-downloads",
                        "--python",
                        venv / "bin/python",
                    ],
                    code="stage_failed",
                    env=env,
                )
                snapshot = staging / "smoke.sqlite3"
                snapshot_database(
                    config.database,
                    snapshot,
                    timeout_seconds=config.command_timeout_seconds,
                )
                self._smoke(venv / "bin/teamup-server", snapshot, asset["version"], env)
                _write_text(release / "REVISION", asset["commit"] + "\n")
                _sync_release(release)
                fsync_directory(self.releases)
            except BaseException:
                shutil.rmtree(release)
                raise
        return release

    def _smoke(self, executable: Path, database: Path, version: str, env: dict) -> None:
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        with subprocess.Popen(
            [
                executable,
                *self.config.smoke_args,
                "--db",
                database,
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
            ],
            stdin=subprocess.DEVNULL,
            env=env,
        ) as process:
            try:
                _wait_for_version(
                    f"http://127.0.0.1:{port}/v1/version",
                    version,
                    self.config.health_timeout_seconds,
                    process,
                )
            finally:
                process.terminate()
                try:
                    process.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()

    def announce(self, job: dict) -> None:
        self._notice(
            "announce",
            "--id",
            job["job_id"],
            "--starts-at",
            job["starts_at"],
            "--ends-at",
            job["ends_at"],
            "--message",
            "A Server update will briefly interrupt sign-ins, messages, tasks, and other Server actions. Connected consoles can reconnect when the Server returns.",
        )

    def finish(self, job: dict, outcome: str) -> None:
        absence = [] if job.get("notice_lead_approved", False) else ["--if-present"]
        self._notice("finish", "--id", job["job_id"], "--outcome", outcome, *absence)

    def _notice(self, *args: str) -> None:
        self._run(
            [
                *self.config.notice_command,
                "maintenance-notice",
                "--db",
                self.config.database,
                *args,
            ],
            code="notice_failed",
            output=True,
        )

    def arm_recovery_guard(self, job: dict) -> None:
        self.check_guard_owner(job)
        _write_text(self.recovery_guard, job["job_id"] + "\n")

    def check_guard_owner(self, job: dict) -> None:
        if (
            entry_mode(self.recovery_guard) is not None
            and self.recovery_guard.read_text().strip() != job["job_id"]
        ):
            raise ValueError("recovery guard belongs to a different deployment")

    def check_prepared_recovery(self, job: dict) -> None:
        if self.current_release() != Path(job["previous_release"]) or not stat.S_ISREG(
            entry_mode(self.config.database) or 0
        ):
            raise ValueError("previous release or recovered database is unavailable")

    def release_recovery_guard(self, job: dict) -> None:
        self.check_guard_owner(job)
        self.check_prepared_recovery(job)
        self.recovery_guard.unlink(missing_ok=True)
        fsync_directory(self.recovery_guard.parent)

    def take_recovery_snapshot(self, job: dict) -> str:
        path = self.config.state_dir / job["job_id"] / "quiesced.sqlite3"
        path.parent.mkdir(mode=0o700, exist_ok=True)
        snapshot_database(
            self.config.database,
            path,
            timeout_seconds=self.config.command_timeout_seconds,
        )
        return file_digest(path)

    def restore_recovery_snapshot(self, job: dict) -> None:
        job_dir = self.config.state_dir / job["job_id"]
        database = self.config.database
        displaced = job_dir / "displaced.sqlite3"
        restore = job_dir / "restore.sqlite3"
        ledger = reconciliation.to_replay(job)
        prepared = entry_mode(restore) is not None
        self._refuse_taken(job)  # settle_taken does too, but only after a new copy was made
        before = self._look_at_sets(job, prepared=prepared)
        if not before.published and self._prepare(job, ledger, prepared=prepared):
            # The copy and the replay take time, and what was found may not be there any more.
            for _ in range(LOOKS):
                last, before = before, self._look_at_sets(job, prepared=prepared)
                if not self.has_changed(last.files, before.files):
                    break
                sleep(LOOK_AGAIN_SECONDS)
            else:
                self._refuse_live("")
        written = {f"{database}{s}" for s, state in zip(_SET, before.files, strict=False) if state}
        moved = [
            source.name.removeprefix(database.name) for change, source, *_ in before.changes
            if change is _move and str(source) in written
        ]
        if before.together and moved:
            record_set(displaced, moved, database)
        self.settle_taken(job)
        for change, *arguments in before.changes:
            try:
                change(*arguments)
            except FileNotFoundError:  # a reader takes its empty files away when it closes
                if str(arguments[0]) in written:
                    raise
        if not before.published:
            _record_file(
                job_dir / RESTORED_FILE, restore,
                displaced_nothing=not before.linked and (before.stale or not before.live),
            )
            fsync_directory(job_dir)
            fsync_directory(database.parent)
            if self.file_states(job)[0] != before.files[0]:  # it is about to be taken away
                self._refuse_live("")
            self._refuse_sidecars()
            if before.live:
                self._take(job, "")
            self.settle_taken(job)
            self._refuse_sidecars()
            try:
                os.link(restore, database)  # unlike a rename, it never replaces a file
            except FileExistsError:
                self._refuse_live("")
        self.drop_prepared_name(job)
        if not before.published:
            self._refuse_sidecars()
        fsync_directory(database.parent)
        fsync_directory(job_dir)

    def _prepare(self, job: dict, ledger: Path | None, *, prepared: bool) -> bool:
        """Make ``restore.sqlite3`` if it is not there as it has to be; say whether it was made."""
        if ledger is not None:
            if self.is_prepared(job, ledger):
                return False
            self.prepare_reconciled_database(job, ledger)
        elif prepared:
            return False
        else:
            self.prepare_restored_database(
                job, self.config.state_dir / job["job_id"] / "restore.sqlite3"
            )
        return True

    def _take(self, job: dict, suffix: str) -> None:
        """Move a live file out of every program's way; what it holds is looked at after that.

        A look at the live path proves nothing about the moment of a later deletion.
        """
        taken = self.config.state_dir / job["job_id"] / TAKEN
        taken.mkdir(mode=0o700, exist_ok=True)
        _move(Path(f"{self.config.database}{suffix}"), taken / f"{MAIN}{suffix}")

    def _taken(self, job: dict) -> tuple[bool, list[str]]:
        """Whether the main file taken away is needed no more, and which others hold content.

        It is the displaced one under its second name, or an unused earlier restore.
        """
        job_dir = self.config.state_dir / job["job_id"]
        main, displaced = job_dir / TAKEN / MAIN, job_dir / "displaced.sqlite3"
        there = entry_mode(main) is not None
        found = [s for s in ("-wal", "-journal") if has_content(Path(f"{main}{s}"))]
        done = there and (
            entry_mode(displaced) is not None and main.samefile(displaced)
            or not found and self._is_unused_restore(job, main)
        )
        return done, [""] * (there and not done) + found

    def _is_unused_restore(self, job: dict, main: Path) -> bool:
        """Whether a file has only what the snapshot, or a recorded replay in it, has."""
        record = self.reconciliation_record(job)
        if record is not None and not record["in_place"]:
            here = {"file": main.lstat().st_ino, "sha256": file_digest(main)}
            if here in ({key: record[key] for key in here}, record["replaces"]):
                return True
        return is_snapshot(main, self.config.state_dir / job["job_id"] / "quiesced.sqlite3")

    def _refuse_taken(self, job: dict) -> None:
        if found := self._taken(job)[1]:
            names = ", ".join(f"{TAKEN}/{MAIN}{suffix}" for suffix in found)
            LOGGER.error(
                "Another program wrote to the live database during the recovery. Its files"
                " are in the job directory: %s. To go on, use restore-by-hand",
                names,
            )
            raise ValueError(f"live database changed during recovery; see {names}")

    def settle_taken(self, job: dict, *, keep: bool = False) -> Path | None:
        """Finish with the files that were taken away; refuse if they hold something unexpected.

        ``keep`` gives such files a lasting name instead, and returns it. An empty
        file is kept too: a program that has it open can still write to it.
        """
        job_dir = self.config.state_dir / job["job_id"]
        taken = job_dir / TAKEN
        if entry_mode(taken) is None:
            return None
        if not keep:
            self._refuse_taken(job)
        done, found = self._taken(job)
        if done:
            os.unlink(taken / MAIN)
        kept = None
        if any(taken.iterdir()):
            kept = unused_name(job_dir)
            os.rename(taken, kept)
        else:
            taken.rmdir()
        fsync_directory(job_dir)
        return kept if found else None

    def _is_placed(self, job: dict) -> bool:
        """Whether the prepared file already has its live name, as a second one."""
        restore = self.config.state_dir / job["job_id"] / "restore.sqlite3"
        return (
            entry_mode(restore) is not None and entry_mode(self.config.database) is not None
            and restore.samefile(self.config.database)
        )

    def drop_prepared_name(self, job: dict) -> None:
        if self._is_placed(job):
            os.unlink(self.config.state_dir / job["job_id"] / "restore.sqlite3")

    def has_unplaced_copy(self, job: dict) -> bool:
        """Whether a prepared database waits for its place."""
        restore = self.config.state_dir / job["job_id"] / "restore.sqlite3"
        return entry_mode(restore) is not None and not self._is_placed(job)

    def _refuse_sidecars(self) -> None:
        """The restored database must not get the writes of another one."""
        for suffix in ("-wal", "-journal"):
            if has_content(Path(f"{self.config.database}{suffix}")):
                self._refuse_live(suffix)

    def file_states(self, job: dict) -> tuple[tuple[int, int, int] | None, ...]:
        """The live and the displaced files that hold content.

        A mere reader, such as the backup, leaves an empty WAL and a ``-shm``.
        """
        displaced = self.config.state_dir / job["job_id"] / "displaced.sqlite3"
        return tuple(
            _state(path) if not suffix or has_content(path) else None
            for main in (self.config.database, displaced) for suffix in _SET
            for path in (Path(f"{main}{suffix}"),)
        )

    def has_changed(self, before: tuple, after: tuple) -> bool:
        """Compare two looks; refuse if another program wrote a sidecar or replaced a main file.

        Another difference can settle: the last reader that closes moves a WAL into its
        main file.
        """
        for suffix, old, new in zip(_SET * 2, before, after, strict=True):
            if old == new:
                continue
            if suffix and new is not None:
                self._refuse_live(suffix)
            if not suffix and (old is None or new is None or old[0] != new[0]):
                self._refuse_live("")
        return before != after

    def _look_at_sets(self, job: dict, *, prepared: bool) -> "_Sets":
        """Decide every change before the first one, so that a refusal changes nothing.

        The main file is linked before a sidecar moves, so that either the live or the
        displaced set is complete at any time (#844).
        """
        database = self.config.database
        displaced = self.config.state_dir / job["job_id"] / "displaced.sqlite3"
        files = self.file_states(job)
        ledger = reconciliation.to_replay(job)
        live = entry_mode(database) is not None
        linked = entry_mode(displaced) is not None
        same = live and linked and os.path.samestat(database.lstat(), displaced.lstat())
        # A previous attempt may already have published the restored database.
        published = live and not same and (
            self._is_placed(job) if prepared
            else linked or self.is_restored_file(job, displaced_nothing=True)
        )
        # A restored database without all of the ledger's decisions, which nobody used.
        stale = False
        if ledger is not None:
            in_place = not same and not prepared and (
                published or live and job["phase"] == "recovery_ready"
            )
            published = in_place and self.is_reconciled(job, ledger)
            stale = live and not same and not published and self.is_unreconciled_copy(job)
            if in_place and not published and not stale:
                LOGGER.error(
                    "The restored database was used before the reconciliation ledger was"
                    " replayed. To go on, use restore-by-hand"
                )
                raise ValueError("the restored database was used without the ledger's decisions")
        settled = published or stale
        changes = []
        orphans = not linked and any(
            has_content(Path(f"{displaced}{suffix}")) for suffix in ("-wal", "-journal")
        )
        if live and orphans and not settled:
            # Nothing shows that the live main file belongs to the displaced sidecars.
            self._refuse_live("")
        elif live and not linked and not settled:
            changes.append((os.link, database, displaced))
        elif live and not same and not settled:
            self._refuse_live("")
        # Writes that are not the displaced set's own must not join it: it has its own
        # already, or the live main file that they belong to is gone.
        closed = linked and not live or any(
            has_content(Path(f"{displaced}{suffix}")) for suffix in ("-wal", "-journal")
        )
        for suffix in ("-wal", "-journal", "-shm"):
            source = Path(f"{database}{suffix}")
            target = Path(f"{displaced}{suffix}")
            if entry_mode(source) is None:
                continue
            occupied = entry_mode(target) is not None
            if suffix != "-shm" and (closed or occupied or settled) and has_content(source):
                self._refuse_live(suffix)
            elif published:
                continue  # empty: its reader may still use it, with the restored database
            elif suffix == "-shm" and (occupied or stale):
                changes.append((os.unlink, source))  # it never holds data
            elif closed and suffix != "-shm" or occupied or stale:
                # A reader such as the backup left it empty. It is not deleted on that look.
                changes.append((self._take, job, suffix))
            else:
                changes.append((_move, source, target))
        together = live and not settled
        return _Sets(live, linked, published, stale, together, tuple(changes), files)

    def prepare_restored_database(self, job: dict, destination: Path) -> None:
        """Copy the verified snapshot to a new file."""
        self._run(
            [
                sys.executable,
                _RESTORE_BACKUP,
                "--snapshot",
                self.config.state_dir / job["job_id"] / "quiesced.sqlite3",
                "--sha256",
                job["snapshot_digest"],
                "--destination",
                destination,
                "--timeout-seconds",
                str(self.config.command_timeout_seconds),
            ],
            code="snapshot_failed",
        )

    def prepare_reconciled_database(self, job: dict, ledger: Path) -> None:
        """Replay the ledger in a new copy of the snapshot, then make it ``restore.sqlite3``.

        The live location never holds a snapshot without the ledger's decisions. A
        run that was stopped starts again from the snapshot, so its result is whole.
        """
        job_dir = self.config.state_dir / job["job_id"]
        fresh = job_dir / FRESH
        # A live database with another ledger's decisions stays known until it is replaced.
        replaces = self._replaceable(job)
        if replaces is None:
            (job_dir / reconciliation.RECORD).unlink(missing_ok=True)  # its file is about to go
        remove_database(fresh)
        try:
            self.prepare_restored_database(job, fresh)
            read, summary = self._replay(job, ledger, fresh)
            if any(has_content(Path(f"{fresh}{suffix}")) for suffix in ("-wal", "-journal")):
                raise ValueError("reconcile-restore left the database open")
            for suffix in ("-wal", "-journal", "-shm"):
                Path(f"{fresh}{suffix}").unlink(missing_ok=True)
            with fresh.open("rb") as file:
                os.fsync(file.fileno())
            self._record_reconciliation(job_dir, fresh, read, summary, replaces=replaces)
        except (OSError, ValueError, HostFailure):
            remove_database(fresh)  # it must not keep a full disk full
            raise
        os.replace(fresh, job_dir / "restore.sqlite3")
        fsync_directory(job_dir)

    def reconcile_in_place(self, job: dict, ledger: Path) -> None:
        """Replay the ledger in a live database whose newer writes must be kept."""
        job_dir = self.config.state_dir / job["job_id"]
        started = job_dir / _STARTED
        interrupted = entry_mode(started) is not None
        _write_text(started, "")
        read, summary = self._replay(job, ledger, self.config.database)
        self._record_reconciliation(
            job_dir, self.config.database, read, summary, in_place=True, interrupted=interrupted
        )
        started.unlink()
        fsync_directory(job_dir)

    def _replay(self, job: dict, ledger: Path, database: Path) -> tuple[dict, dict]:
        read = reconciliation.identity(ledger)
        summary = reconciliation.replay(job, ledger, database, self._run)
        reconciliation.check_kept(job, ledger)
        if reconciliation.identity(ledger) != read:
            LOGGER.error("The reconciliation ledger %s changed while it was replayed", ledger)
            raise ValueError("the reconciliation ledger changed while it was replayed")
        return read, summary

    @staticmethod
    def _record_reconciliation(
        job_dir: Path, database: Path, read: dict, summary: dict, *,
        replaces: dict | None = None, in_place: bool = False, interrupted: bool = False,
    ) -> None:
        content = {
            # A file keeps its number when it is renamed into the live location.
            "file": database.lstat().st_ino,
            "sha256": file_digest(database),
            "ledger": read,
            # A database that holds more than the snapshot and the ledger's decisions.
            "in_place": in_place,
            "replaces": replaces,
            "to_check": reconciliation.to_check(summary),
            # A run whose result was lost may have found more to check.
            "earlier_result_lost": interrupted,
            "result": summary,
        }
        _write_text(job_dir / reconciliation.RECORD, json.dumps(content, indent=2) + "\n")

    def reconciliation_record(self, job: dict) -> dict | None:
        return reconciliation.read_record(self.config.state_dir / job["job_id"])

    def live_record(self, job: dict) -> dict | None:
        """The record of a replay, if it is about the live database."""
        record = self.reconciliation_record(job)
        if record is None or entry_mode(self.config.database) is None:
            return None
        return record if self.config.database.lstat().st_ino == record["file"] else None

    def _replaceable(self, job: dict) -> dict | None:
        """The live database, if a replay put it in place and nobody has used it since."""
        record = self.reconciliation_record(job)
        database = self.config.database
        if record is None or record["in_place"] or entry_mode(database) is None:
            return None
        if any(has_content(Path(f"{database}{suffix}")) for suffix in ("-wal", "-journal")):
            return None
        live = {"file": database.lstat().st_ino, "sha256": file_digest(database)}
        known = ({key: record[key] for key in live}, record["replaces"])
        return live if live in known else None

    def is_prepared(self, job: dict, ledger: Path) -> bool:
        """Whether ``restore.sqlite3`` is the snapshot with this ledger's decisions."""
        restore = self.config.state_dir / job["job_id"] / "restore.sqlite3"
        record = self.reconciliation_record(job)
        return (
            record is not None
            and entry_mode(restore) is not None
            and restore.lstat().st_ino == record["file"]
            and file_digest(restore) == record["sha256"]
            and reconciliation.is_replayed(record, ledger)
        )

    def is_reconciled(self, job: dict, ledger: Path, *, grown: bool = False) -> bool:
        """Whether this ledger, as it is now, was replayed in the live database.

        With ``grown``, new entries at its end are accepted: the previous release may
        have started, and then they are its own.
        """
        record = self.live_record(job)
        return record is not None and reconciliation.is_replayed(record, ledger, grown=grown)

    def is_unreconciled_copy(self, job: dict) -> bool:
        """Whether the live database is an earlier restore that nobody wrote to."""
        if self._replaceable(job) is not None:
            return True
        database = self.config.database
        job_dir = self.config.state_dir / job["job_id"]
        return (
            (
                entry_mode(job_dir / "displaced.sqlite3") is not None
                or job["phase"] == "recovery_ready"
                or self.is_restored_file(job)
            )
            and not any(has_content(Path(f"{database}{s}")) for s in ("-wal", "-journal"))
            and is_snapshot(database, job_dir / "quiesced.sqlite3")
        )

    def service_definition(self) -> reconciliation.Service | None:
        """The effective start command of the unit; None if it cannot be determined."""
        command = reconciliation.definition_command(self.config.start_command)
        if command is None:
            return None
        try:
            output = self._run(command, code="service_definition", output=True).stdout
        except (HostFailure, ValueError):  # it says so in the log; or no text
            return None
        return reconciliation.read_definition(
            output, self.config.database, user_unit="--user" in command
        )

    def candidate_ledgers(self) -> set[Path | None]:
        """What the started candidate runs with; it is seen before it accepts a request."""
        deadline = monotonic() + self.config.health_timeout_seconds
        while True:
            up = not self.is_down()  # first, so that a Server that listens is also looked for
            running = set(reconciliation.running_ledgers(self.config.database))
            if running:
                return running
            if up or monotonic() >= deadline:
                return self._defined_ledger()
            sleep(0.05)

    def ledgers_in_use(self, job: dict, *, candidate: bool) -> set[Path | None]:
        """What the candidate runs with, or if nothing is known yet, what it must have run with.

        ``candidate`` says that ``current`` points to it.
        """
        previous = Path(job["previous_release"])
        releases = (previous, Path(job["candidate"]))

        def is_counted(program: list[str]) -> bool:
            if "ledger" not in job:  # what the previous release runs with is not known either
                return True
            release = reconciliation.release_of(program, releases)
            if release is None and not candidate:
                return self._version_when_up() != job["previous_version"]
            return release != previous

        running = set(reconciliation.running_ledgers(self.config.database, is_counted))
        if running or job.get("ledgers_seen") or ("ledger" in job and not candidate):
            return running
        defined = self._defined_ledger()
        if not defined and "ledger" not in job:
            return self._configured_ledger()
        if not defined:
            LOGGER.warning("It was not seen which reconciliation ledger the new release used")
        return defined

    def _version_when_up(self) -> str | None:
        """The version of a Server that may have been started a moment ago."""
        deadline = monotonic() + self.config.health_timeout_seconds
        while (version := self.version()) is None and monotonic() < deadline:
            sleep(0.1)
        return version

    def _defined_ledger(self) -> set[Path | None]:
        service = self.service_definition()
        return set() if service is None else {service.ledger}

    def _configured_ledger(self) -> set[Path | None]:
        value = self.config.reconciliation_ledger
        if value is None:
            return set()
        return {None if value == NO_LEDGER else Path(os.path.realpath(value))}

    def find_ledger(self, job: dict) -> dict:
        """Learn the ledger before an update, while a refusal costs nothing.

        The running process counts first, then the service definition, then what the
        operator configured. They may be unknown, but not contradict each other.
        """
        running = reconciliation.running_ledgers(self.config.database)
        service = self.service_definition()
        sources = {
            "running Server": set(running),
            "service definition": set() if service is None else {service.ledger},
            "worker configuration": self._configured_ledger(),
        }
        ledgers = set().union(*sources.values())
        if not ledgers:
            LOGGER.error(
                "It cannot be determined whether the Server uses a reconciliation ledger: no"
                " running Server process of the database was found, and the service definition"
                " could not be read. Set reconciliation_ledger in the worker configuration to the"
                ' path of the ledger, or to "none" if the Server has no such option'
            )
            raise HostFailure("ledger_unknown")
        if len(ledgers) > 1:
            LOGGER.error(
                "The reconciliation ledgers differ: %s. If the service definition was changed,"
                " restart the application service first",
                "; ".join(
                    f"{name}: {', '.join(sorted(str(path or 'no ledger') for path in paths))}"
                    for name, paths in sources.items() if paths
                ),
            )
            raise HostFailure("ledger_unknown")
        source = next(name for name, paths in sources.items() if paths)
        [ledger] = ledgers
        if ledger is None:
            return {"path": None, "found": False, "source": source}
        if running:
            users = {reconciliation.user_name(owner) for owner in running[ledger]}
        elif service is not None:
            users = {service.user}
        else:  # the restored database belongs to whom the live one belongs to now
            users = {reconciliation.user_name(self.config.database.stat().st_uid)}
        if (obstacle := reconciliation.obstacle(job, ledger, users)) is not None:
            LOGGER.error("The reconciliation ledger could not be replayed: %s", obstacle)
            raise HostFailure("ledger_unusable")
        return {**reconciliation.describe(ledger), "source": source}

    def is_restored_file(self, job: dict, *, displaced_nothing: bool = False) -> bool:
        """Whether the live database is the file that this job put in place.

        With ``displaced_nothing``, only if no main database file was there before.
        """
        try:
            recorded = (self.config.state_dir / job["job_id"] / RESTORED_FILE).read_text()
            number = self.config.database.lstat().st_ino
        except FileNotFoundError:
            return False
        alone = f"{number} {_DISPLACED_NOTHING}\n"
        return recorded == alone or (not displaced_nothing and recorded == f"{number}\n")

    def has_restored_database(self, job: dict) -> bool:
        """Whether the live database is recorded as restored, and no other file contradicts it."""
        job_dir = self.config.state_dir / job["job_id"]
        displaced = job_dir / "displaced.sqlite3"
        return (
            self.is_restored_file(job)
            and not self.has_unplaced_copy(job)
            and not (entry_mode(displaced) is not None and self.config.database.samefile(displaced))
        )

    @staticmethod
    def _refuse_live(suffix: str) -> None:
        LOGGER.error(
            "Live database%s is not known to belong to what an earlier attempt displaced."
            " To go on, use restore-by-hand",
            suffix,
        )
        raise ValueError("live database changed during recovery")

    def prepare_release_metadata(self, job: dict) -> None:
        previous = Path(job["previous_release"])
        candidate = Path(job["candidate"])
        _write_text(candidate / "previous-release", str(previous) + "\n")
        for name in ("REVISION", "previous-release"):
            alias = self.config.install_root / name
            target = Path("current") / name
            if stat.S_ISLNK(entry_mode(alias) or 0) and alias.readlink() == target:
                continue
            saved = previous / name
            if entry_mode(saved) is None:
                try:
                    content = alias.read_text()
                except FileNotFoundError:
                    pass
                else:
                    _write_text(saved, content)
            _publish_symlink(alias, target)


def _publish_symlink(path: Path, target: Path) -> None:
    with TemporaryDirectory(prefix=".link-", dir=path.parent) as workspace:
        pending = Path(workspace) / path.name
        pending.symlink_to(target)
        os.replace(pending, path)
    fsync_directory(path.parent)


def remove_database(path: Path) -> None:
    """Its sidecars go first, so that a stop leaves none of them without it."""
    for suffix in ("-wal", "-journal", "-shm", ""):
        Path(f"{path}{suffix}").unlink(missing_ok=True)


def equal_files(first: Path, second: Path, *, ignored=()) -> bool:
    with first.open("rb") as left, second.open("rb") as right:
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


def is_snapshot(database: Path, snapshot: Path) -> bool:
    """Compare the pages; the restore writes the counters in the header again."""
    return equal_files(database, snapshot, ignored=_REWRITTEN_HEADER)


def _move(source: Path, target: Path) -> None:
    """Move a file to a free name in a job directory.

    Only the worker creates files there, under its lock, so the name stays free after
    the look. The name in the live place can be taken by anybody; see ``os.link`` above.
    """
    if entry_mode(target) is not None:  # a person may have put it there; a rename would replace it
        raise FileExistsError("a recovered file already has this name")
    os.rename(source, target)


def unused_name(directory: Path) -> Path:
    paths = (directory / f"set-aside-{number}" for number in count(1))
    return next(path for path in paths if entry_mode(path) is None)


def _set_record(main: Path) -> Path:
    return main.with_suffix(".set")


def _set_line(main: Path, suffix: str, beside: Path) -> str:
    return f"{main.lstat().st_ino} {suffix} {Path(f'{beside}{suffix}').lstat().st_ino}"


def record_set(main: Path, suffixes: list[str], beside: Path) -> None:
    """Write down, by inode number, which sidecars stand ``beside`` before they become main's.

    Lines are only added, and a torn one matches no file.
    """
    with _set_record(main).open("a") as file:
        for suffix in suffixes:
            file.write(f"\n{_set_line(beside, suffix, beside)}\n")
        file.flush()
        os.fsync(file.fileno())


def is_recorded_set(main: Path, suffix: str) -> bool:
    """Whether this sidecar stood beside this main file when a recovery moved them."""
    record = _set_record(main)
    if entry_mode(record) is None:
        return False
    return f"{_set_line(main, suffix, main)}\n" in record.read_text().splitlines(keepends=True)


def has_content(path: Path) -> bool:
    try:
        return entry_mode(path) is not None and path.lstat().st_size > 0
    except FileNotFoundError:  # a reader has just closed
        return False


def _record_file(record: Path, target: Path, *, displaced_nothing: bool) -> None:
    """Identify a file before it is published; a torn record matches no file."""
    note = f" {_DISPLACED_NOTHING}" if displaced_nothing else ""
    with record.open("w") as file:
        file.write(f"{target.lstat().st_ino}{note}\n")
        file.flush()
        os.fsync(file.fileno())


def _write_text(path: Path, content: str) -> None:
    with TemporaryDirectory(prefix=".write-", dir=path.parent) as workspace:
        temporary = Path(workspace) / path.name
        with temporary.open("w") as file:
            file.write(content)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
    fsync_directory(path.parent)


def _sync_release(release: Path) -> None:
    for directory, _, files in os.walk(release, topdown=False):
        for name in files:
            path = Path(directory) / name
            if not path.is_symlink():
                with path.open("rb") as entry:
                    os.fsync(entry.fileno())
        fsync_directory(Path(directory))
