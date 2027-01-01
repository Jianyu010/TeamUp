"""Production composition root for the TeamUp server."""

import argparse
import json
import logging
import os
import socket
import sys
from collections.abc import AsyncIterator, Callable, Generator, Iterator, Mapping
from contextlib import asynccontextmanager, contextmanager, nullcontext
from datetime import timedelta
from ipaddress import ip_address
from pathlib import Path
from threading import Thread
from typing import Any

import uvicorn
from fastapi import FastAPI

from . import account_cli, ledger_repair, personal
from .admin_updates import ServerUpdateSocket
from .collaboration import Collaboration, CollaborationError
from .gateway import Gateway
from .host_observations import HostObservations
from .http_limits import IDLE_CONNECTION_SECONDS
from .liveness import LivenessPolicy
from .maintenance import MAINTENANCE_CADENCE, Maintenance
from .maintenance_notices import MaintenanceNotices
from .maintenance_notices import cli as maintenance_notice_cli
from .operational_events import OperationalEvents
from .presence import Presence
from .private_paths import (
    FIRST_SETUP_MARKER,
    PrivatePathError,
    WindowsStorageGuard,
    consume_first_setup_marker,
    create_private_directory,
    name_is_absent,
    private_identity,
    require_windows_private,
    require_windows_sidecar,
    verify_private_tree,
)

_LOGGER = logging.getLogger(__name__)
_TRACER_MAX_PERIOD_SECONDS = 60
_MAX_LEGACY_RETENTION_HOURS = 876_000
# The core drains running work for this long; the release itself has no limit.
_STORAGE_CLOSE_TIMEOUT_SECONDS = 30.0
# How long the stop waits for that close before it lets the process exit.
_STORAGE_CLOSE_WAIT_SECONDS = 35.0
# The write test of the health check (docs/modules/server-health.md).
_WRITE_TEST_CADENCE = timedelta(seconds=5)
_STORAGE_NOT_RELEASED = 5  # The exit code, fixed by windows-server-storage-proposal.md.
_EMPTY_LEDGER_WARNING = (
    "Warning: the reconciliation ledger is empty. This database holds no hidden room, because none was "
    "made yet or all were purged, so this command cannot tell whether a ledger was lost. If it was, the "
    "decisions made after the backup are lost too: accounts that were disabled, memberships that ended, "
    "invitations that were revoked, and private rooms that were closed are back. So are old passwords, "
    "revoked grants, ended bindings and retired members, and rooms that were made private are public. "
    "Hidden rooms made since are missing. If this deployment had a ledger, find it and restore the backup "
    "again before the Server starts."
)

_EMPTY_LEDGER_ACCEPTED = (
    "The reconciliation ledger is empty, and this database records that this was accepted for good with "
    "--accept-incomplete-ledger. So this is expected. Do not restore the backup again: that would undo the "
    "acceptance. If decisions were recorded since then, the ledger has been lost again: look for it before the "
    "Server starts."
)


def create_app(
    db_path: str | Path,
    enrollment_keys: Mapping[str, str] | None = None,
    *,
    task_stall_after: int | None = None,
    task_reminder_interval: int | None = None,
    leadership_deaf_grace: int | None = None,
    clock=None,
    maintenance_cadence: timedelta | None = MAINTENANCE_CADENCE,
    liveness: LivenessPolicy | None = None,
    allow_private_room_creation: bool = True,
    allow_room_hiding: bool = False,
    record_access_decisions: bool = False,
    private_archive_dir: str | Path | None = None,
    private_archive_destination: str | None = None,
    private_archive_policy_summary: str | None = None,
    ordinary_backup_summary: str | None = None,
    reconciliation_ledger_path: Path | None = None,
) -> FastAPI:
    archive = Path(private_archive_dir) if private_archive_dir is not None else None
    setup = _require_windows_database(Path(db_path), archive, allow_create=True)
    return _compose(
        db_path,
        enrollment_keys or {},
        task_stall_after=task_stall_after,
        task_reminder_interval=task_reminder_interval,
        leadership_deaf_grace=leadership_deaf_grace,
        clock=clock,
        maintenance_cadence=maintenance_cadence,
        liveness=liveness,
        allow_private_room_creation=allow_private_room_creation,
        allow_room_hiding=allow_room_hiding,
        record_access_decisions=record_access_decisions,
        private_archive_dir=private_archive_dir,
        private_archive_destination=private_archive_destination,
        private_archive_policy_summary=private_archive_policy_summary,
        ordinary_backup_summary=ordinary_backup_summary,
        reconciliation_ledger_path=reconciliation_ledger_path,
        setup=setup,
    ).app


class _StorageClose:
    """Whether the Server started closing its storage, shared with `_Server`."""

    def __init__(self) -> None:
        self.started = False


def _compose(
    db_path: str | Path,
    enrollment_keys: Mapping[str, str],
    *,
    task_stall_after: int | None = None,
    task_reminder_interval: int | None = None,
    leadership_deaf_grace: int | None = None,
    clock=None,
    maintenance_cadence: timedelta | None = MAINTENANCE_CADENCE,
    liveness: LivenessPolicy | None = None,
    allow_private_room_creation: bool = True,
    allow_room_hiding: bool = False,
    record_access_decisions: bool = False,
    private_archive_dir: str | Path | None = None,
    private_archive_destination: str | None = None,
    private_archive_policy_summary: str | None = None,
    ordinary_backup_summary: str | None = None,
    reconciliation_ledger_path: Path | None = None,
    setup: dict | None = None,
    storage_close: _StorageClose | None = None,
    local_owner: bool = False,
) -> Gateway:
    storage_close = storage_close if storage_close is not None else _StorageClose()
    if setup is None:
        archive = Path(private_archive_dir) if private_archive_dir is not None else None
        setup = _require_windows_database(Path(db_path), archive, allow_create=True)
    # Opening it would first update its schema, which an older desktop could then not open.
    guard = _storage_guard(setup)
    if not local_owner and Collaboration.is_personal_database(db_path, guarded=guard is not None):
        raise ValueError(personal.SHARED_REFUSAL)
    collaboration = Collaboration(
        db_path,
        enrollment_keys,
        task_stall_after=task_stall_after,
        task_reminder_interval=task_reminder_interval,
        leadership_deaf_grace=leadership_deaf_grace,
        clock=clock,
        liveness=liveness,
        allow_private_room_creation=allow_private_room_creation,
        allow_room_hiding=allow_room_hiding,
        record_access_decisions=record_access_decisions,
        private_archive_dir=private_archive_dir,
        private_archive_destination=private_archive_destination,
        private_archive_policy_summary=private_archive_policy_summary,
        ordinary_backup_summary=ordinary_backup_summary,
        reconciliation_ledger_path=reconciliation_ledger_path,
        storage_guard=guard,
        allow_create=bool(setup.get("allow_create")),
    )
    try:
        if local_owner:
            collaboration.ensure_local_owner()
        elif collaboration.has_local_owner():
            raise ValueError(personal.SHARED_REFUSAL)
    except BaseException:
        collaboration.close()
        raise
    period = (
        min(
            task_stall_after,
            task_reminder_interval,
            _TRACER_MAX_PERIOD_SECONDS,
        )
        if task_stall_after is not None and task_reminder_interval is not None
        else None
    )
    # The desktop package updates a personal Server, so that mode has no runner.
    runner_socket = None if local_owner else os.environ.get("TEAMUP_SERVER_UPDATE_SOCKET")
    gateway = Gateway(
        collaboration,
        Presence(collaboration),
        task_tracer_period=period,
        host=HostObservations(Path(db_path).resolve().parent),
        event_log=OperationalEvents(),
        maintenance_notice=MaintenanceNotices(db_path, clock=clock).current,
        server_update_runner=ServerUpdateSocket(Path(runner_socket)) if runner_socket else None,
    )
    gateway._collaboration = collaboration  # type: ignore[attr-defined]
    gateway_lifespan = gateway.app.router.lifespan_context

    closer: Thread | None = None

    def begin_close() -> None:
        """Start the close once. The release itself has no limit, so it runs in a
        daemon thread and the exit code comes from the core's public storage_released()."""
        nonlocal closer
        if closer is None:
            storage_close.started = True
            closer = Thread(
                target=collaboration.close,
                kwargs={"timeout": _STORAGE_CLOSE_TIMEOUT_SECONDS},
                name="teamup-storage-close",
                daemon=True,
            )
            closer.start()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if collaboration.ledger_recorded is not None:  # said here, because uvicorn has set up its log now
            logging.getLogger("uvicorn.error").info(collaboration.ledger_recorded)
        collaboration.leave_out_time_off()  # Before anything judges a room.
        collaboration.start_liveness()
        try:
            collaboration.hold_database_open()
            # None leaves maintenance out, for tests that move the clock themselves.
            with (
                Maintenance(
                    collaboration.maintain_rooms, maintenance_cadence, collaboration.write_turn
                )
                if maintenance_cadence is not None
                else nullcontext(),
                Maintenance(collaboration.retry_storage, _WRITE_TEST_CADENCE)
                if maintenance_cadence is not None
                else nullcontext(),
            ):
                try:
                    async with gateway_lifespan(app):
                        yield
                finally:
                    # The stop begins before the maintenance loops end, so that a
                    # write test or probe that waits for the write turn gives up at
                    # once instead of holding the stop for its five seconds.
                    begin_close()
        finally:
            begin_close()
            closer.join(_STORAGE_CLOSE_WAIT_SECONDS)  # type: ignore[union-attr]

    gateway.app.router.lifespan_context = lifespan
    return gateway


class _Server(uvicorn.Server):
    def __init__(
        self, config: uvicorn.Config, gateway: Gateway, *, storage_close: _StorageClose,
        stopped: Callable[[], None] | None = None,
    ):
        super().__init__(config)
        self._gateway = gateway
        self._collaboration: Any = getattr(gateway, "_collaboration", None)
        self._storage_close = storage_close
        self._stopped = stopped

    @contextmanager
    def capture_signals(self) -> Generator[None, None, None]:
        with super().capture_signals():
            yield
            if self._stopped is not None:
                self._stopped()
            # Here, because uvicorn raises the stop signal again when this block ends,
            # and the default handler would end the process with the signal instead.
            if self._storage_close.started and not self._collaboration.storage_released():
                _LOGGER.error("The storage was not released, so the Server exits with code %d",
                              _STORAGE_NOT_RELEASED)
                raise SystemExit(_STORAGE_NOT_RELEASED)

    async def shutdown(self, sockets: list[socket.socket] | None = None) -> None:
        self._gateway.stop_streams()
        await super().shutdown(sockets=sockets)


def _loopback(host: str) -> bool:
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return False


def _positive_seconds(value: str) -> int:
    try:
        seconds = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("Expected a positive integer") from None
    if seconds <= 0:
        raise argparse.ArgumentTypeError("Expected a positive integer")
    return seconds


def _enrollment_keys() -> dict[str, str]:
    try:
        keys = json.loads(os.environ.get("TEAMUP_ENROLLMENT_KEYS", "{}"))
    except ValueError:
        raise ValueError("TEAMUP_ENROLLMENT_KEYS must be a JSON object") from None
    if isinstance(keys, dict):
        return keys
    raise ValueError("TEAMUP_ENROLLMENT_KEYS must be a JSON object")



def _consume_marker(root: Path) -> bool:
    try:
        return consume_first_setup_marker(root)
    except PrivatePathError as exc:
        raise ValueError(exc.category) from None


def _require_windows_database(
    db: Path, archive: Path | None = None, *, allow_create: bool = False
) -> dict:
    identities: dict[str, object] = {"allow_create": False}
    if sys.platform != "win32":
        return identities
    try:
        require_windows_private(db.parent)
        creating = not db.exists()
        if not creating:
            require_windows_private(db, directory=False)
            if db.stat().st_size == 0:
                raise ValueError("private_path_database_uninitialized")
            identities["db"] = private_identity(db)
        else:
            try:
                for suffix in ("-wal", "-shm", "-journal"):
                    if not name_is_absent(db.parent / f"{db.name}{suffix}"):
                        raise ValueError("private_path_sidecar")
            except PrivatePathError:
                # A look that failed is not a definite "not found", so a leftover
                # sidecar may be there; the published check owns that rule (#844).
                raise ValueError("private_path_sidecar") from None
            marker = db.parent / FIRST_SETUP_MARKER
            if not allow_create or not marker.exists():
                raise ValueError("private_path_marker_missing")
            require_windows_private(marker, directory=False)
        for suffix in ("-wal", "-shm", "-journal"):
            # An absent sidecar passes. A dangling link is refused, as SQLite could
            # follow it out of the private folder.
            require_windows_sidecar(f"{db}{suffix}")
        if archive is not None:
            if archive.exists():
                require_windows_private(archive)
            else:
                create_private_directory(archive)
        if creating:
            if not name_is_absent(db):
                raise ValueError("private_path_identity_changed")
            if not _consume_marker(db.parent):
                raise ValueError("private_path_marker_missing")
            identities["allow_create"] = True
        else:
            _consume_marker(db.parent)
    except PrivatePathError as exc:
        raise ValueError(exc.category) from None
    return identities


_APPLIED_HERE = (
    "As far as the database and the witness show, this database has applied all the lost entries itself. So "
    "no access was ended and nothing was undone. Open rooms got new time. The lost entries can no longer be "
    "replayed: a restore from a backup older than the lost decisions will be refused. Take a new backup now. "
    "If this database is a restored backup, run the command again now without the option, before the Server "
    "starts. Otherwise decisions can be missing."
)
_ALL_ENDED = (
    "All access was ended. BEFORE you reset any password, look at rooms_to_check. A public room among them may "
    "have been hidden or made private. A private room among them may have been closed: it is open again. If a "
    "public room has to be private, first reset only the password of one person who is trusted there, and let "
    "that person make it private. Then reset the others, and only for accounts that should still exist. "
    "closes_at is the deadline of each room."
)


def _say_first(warning: str) -> None:
    print(warning, file=sys.stderr, flush=True)


def _storage_guard(setup: dict):
    if sys.platform != "win32":
        return None
    return WindowsStorageGuard(
        expected_identity=setup.get("db"),
        expect_absent=bool(setup.get("allow_create")),
    )


@contextmanager
def _offline_core(
    db_path: Path, setup: dict, *, ledger: Path | None = None, record_access_decisions: bool = False
) -> Iterator[Collaboration]:
    """Open the database for one command, which exits with 5 if it cannot be released."""
    core = Collaboration(
        db_path, {},
        storage_guard=_storage_guard(setup),
        allow_create=bool(setup.get("allow_create")),
        reconciliation_ledger_path=ledger,
        record_access_decisions=record_access_decisions,
    )
    try:
        yield core
    finally:
        released = core.close()
    if not released:
        raise SystemExit(5)


def _serve_personal(argv: list[str]) -> None:
    options = personal.arguments(argv)
    with personal.data_directory(options, _enrollment_keys, Collaboration.require_personal_database) as data:
        storage_close = _StorageClose()
        try:
            Collaboration.require_personal_database(data.database)
            gateway = _compose(data.database, {}, storage_close=storage_close, local_owner=True)
        except (OSError, ValueError, CollaborationError) as exc:
            personal.refuse(*personal.database_refusal(exc, data.path))
        personal.add_local_proof(
            gateway.app, data.key, gateway._collaboration.open_local_owner_session  # type: ignore[attr-defined]
        )
        config = uvicorn.Config(
            personal.LocalRequests(gateway.app),
            # The listener is an asyncio socket of its own class, which other loops ignore.
            loop="asyncio",
            ws="none",  # No route has one, and LocalRequests answers HTTP only.
            timeout_keep_alive=IDLE_CONNECTION_SECONDS,
            timeout_graceful_shutdown=5,
            access_log=False,
        )
        server = _Server(
            config, gateway, storage_close=storage_close, stopped=data.remove_socket
        )
        try:
            listener = data.listen()
        except OSError as exc:
            personal.refuse(*personal.socket_refusal(exc))
        if options.stop_with_stdin:
            personal.stop_with_stdin(server)
        _run(server, sockets=[listener])


def _run(server: _Server, **options: list[socket.socket]) -> None:
    try:
        server.run(**options)
    except SystemExit as stop:
        if stop.code == _STORAGE_NOT_RELEASED:
            # An ordinary exit would first wait for the request thread that is still
            # stuck in the storage. The signal did not wait for it either.
            os._exit(_STORAGE_NOT_RELEASED)
        raise


def main() -> None:
    if sys.argv[1:2] == ["personal"]:
        _serve_personal(sys.argv[2:])
        return

    if sys.argv[1:2] in (["provision"], ["verify"]):
        command = sys.argv[1]
        parser = argparse.ArgumentParser(
            description="Create or verify an owner-only private directory"
        )
        parser.add_argument("--path", required=True, type=Path)
        parser.add_argument("--for-migration", action="store_true")
        args = parser.parse_args(sys.argv[2:])
        try:
            if command == "provision":
                if args.path.exists():
                    parser.error("private_path_exists")
                create_private_directory(args.path)
                if not args.for_migration:
                    marker = args.path / FIRST_SETUP_MARKER
                    if marker.exists():
                        parser.error("private_path_marker")
                    # Private at creation, whatever the system's default permissions are.
                    marker.touch(exist_ok=False, mode=0o600)
            else:
                verify_private_tree(args.path)
        except PrivatePathError as exc:
            parser.error(exc.describe())
        print("ok")
        return

    if sys.argv[1:2] == ["maintenance-notice"]:
        maintenance_notice_cli.main(sys.argv[2:])
        return

    if sys.argv[1:2] == ["rotate-sync-generation"]:
        parser = argparse.ArgumentParser(
            description="Rotate room sync generation before serving a restored database"
        )
        parser.add_argument("--db", required=True, type=Path)
        args = parser.parse_args(sys.argv[2:])
        if not args.db.is_file():
            parser.error("--db must point to the existing restored database")
        try:
            setup = _require_windows_database(args.db)
            with _offline_core(args.db, setup) as core:
                core.rotate_server_generation()
        except (ValueError, CollaborationError, PrivatePathError) as exc:
            parser.error(str(exc))
        return

    if sys.argv[1:2] == ["reconcile-restore"]:
        parser = argparse.ArgumentParser(
            description="Reconcile a restored database against the deployment's reconciliation ledger before promotion"
        )
        parser.add_argument("--db", required=True, type=Path)
        parser.add_argument(
            "--ledger",
            required=True,
            type=Path,
            help="Deployment-scoped reconciliation ledger recording closures, revocations, and account disables",
        )
        parser.add_argument(
            "--accept-incomplete-ledger",
            action="store_true",
            help=(
                "Accept for good, in this one run, that the ledger lost entries. Unless the database has "
                "applied them all, this ends every password, session, connection, grant and invitation. "
                "Read 'A ledger that is lost for good' in the Server backup guide first."
            ),
        )
        args = parser.parse_args(sys.argv[2:])
        if not args.db.is_file():
            parser.error("--db must point to the existing restored database")
        try:
            if args.accept_incomplete_ledger:
                ledger_repair.require_private_folder(args.ledger)
            setup = _require_windows_database(args.db)
            with _offline_core(args.db, setup) as core:
                summary = core.reconcile_restored_database(
                    ledger_path=args.ledger,
                    require_ledger=True,
                    accept_incomplete_ledger=_say_first if args.accept_incomplete_ledger else None,
                )
                print(json.dumps(summary))
                if "incomplete_ledger" in summary:
                    applied_here = summary["incomplete_ledger"]["applied_here"]
                    print(_APPLIED_HERE if applied_here else _ALL_ENDED, file=sys.stderr)
                elif not summary["ledger_entries_applied"]:
                    accepted = summary.get("empty_ledger_accepted")
                    print(_EMPTY_LEDGER_ACCEPTED if accepted else _EMPTY_LEDGER_WARNING, file=sys.stderr)
        except (ValueError, CollaborationError, PrivatePathError) as exc:
            parser.error(str(exc))
        return

    if sys.argv[1:2] == ["repair-ledger"]:
        parser = ledger_repair.parser()
        args = parser.parse_args(sys.argv[2:])
        if not args.db.is_file():
            parser.error("--db must point to the existing database")
        try:
            setup = _require_windows_database(args.db)
            ledger_repair.run(args, _storage_guard(setup))
        except (OSError, ValueError, CollaborationError, PrivatePathError) as exc:
            parser.error(str(exc))
        return

    if sys.argv[1:2] == ["accounts"]:
        parser = account_cli.parser()
        args = parser.parse_args(sys.argv[2:])
        try:
            account_cli.check_ledger(args)
            setup = _require_windows_database(
                args.db, allow_create=args.command == "create"
            )
            with _offline_core(
                args.db, setup, ledger=args.ledger,
                record_access_decisions=args.record_access_decisions,
            ) as core:
                account_cli.check_recording(args, core)
                if args.command == "disable":
                    core.leave_out_time_off()  # It judges the private rooms that trusted the account.
                account_cli.run(args, core)
        except (ValueError, CollaborationError, PrivatePathError) as exc:
            parser.error(str(exc))
        return

    parser = argparse.ArgumentParser(
        description="Run the TeamUp server",
        epilog=(
            "Use 'teamup-server accounts --help' to administer accounts or "
            "'teamup-server maintenance-notice --help' to announce planned maintenance."
        ),
    )
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", default=8765, type=int)
    parser.add_argument("--tls-cert", type=Path)
    parser.add_argument("--tls-key", type=Path)
    parser.add_argument("--task-stall-after", type=_positive_seconds)
    parser.add_argument("--task-reminder-interval", type=_positive_seconds)
    parser.add_argument("--liveness", action="store_true", help="Enable reply and idle timers")
    parser.add_argument("--liveness-reply-after", type=_positive_seconds, default=600)
    parser.add_argument("--liveness-check-grace", type=_positive_seconds, default=300)
    parser.add_argument("--liveness-idle-after", type=_positive_seconds, default=3600)
    parser.add_argument("--liveness-idle-grace", type=_positive_seconds, default=600)
    parser.add_argument("--liveness-alert-interval", type=_positive_seconds, default=600)
    parser.add_argument(
        "--leadership-deaf-grace", type=_positive_seconds,
        help="Seconds a leader may stay online but unwakeable in a room before losing leadership (default 1800)",
    )
    parser.add_argument(
        "--allow-private-rooms",
        action="store_true",
        default=True,
        help="Allow creating invite-only private rooms (enabled by default)",
    )
    parser.add_argument(
        "--allow-room-hiding",
        action="store_true",
        help="Let people hide a room that already exists, and open a hidden room again. Needs "
        "--reconciliation-ledger. Turn it on only after the update to this release is accepted: the "
        "release before cannot restore what it writes",
    )
    parser.add_argument(
        "--record-access-decisions",
        action="store_true",
        help="Also record password changes, revoked grants, ended bindings, retired members and rooms made "
        "private in the ledger, so that a restore keeps them. Needs --reconciliation-ledger. Turn it on only "
        "after the update to this release is accepted: the release before cannot read what it writes",
    )
    parser.add_argument(
        "--private-archive-dir",
        type=Path,
        help="Deployment-owned directory for opt-in indefinite private-room archives",
    )
    parser.add_argument(
        "--reconciliation-ledger",
        type=Path,
        help="Append-only deployment-scoped reconciliation ledger stored outside the SQLite database",
    )
    parser.add_argument("--room-retention-hours", type=int, help="Deprecated; history is retained indefinitely")
    parser.add_argument("--dm-retention-hours", type=int, help="Deprecated; history is retained indefinitely")
    args = parser.parse_args()
    if not 0 <= args.port <= 65535:
        parser.error("--port must be between 0 and 65535")
    if args.room_retention_hours is not None and not (
        1 <= args.room_retention_hours <= _MAX_LEGACY_RETENTION_HOURS
    ):
        parser.error(
            f"--room-retention-hours must be an integer between 1 and {_MAX_LEGACY_RETENTION_HOURS}"
        )
    if args.dm_retention_hours is not None and not (
        1 <= args.dm_retention_hours <= _MAX_LEGACY_RETENTION_HOURS
    ):
        parser.error(
            f"--dm-retention-hours must be an integer between 1 and {_MAX_LEGACY_RETENTION_HOURS}"
        )
    if args.room_retention_hours is not None or args.dm_retention_hours is not None:
        logging.getLogger("uvicorn.error").warning(
            "The room and DM retention options are deprecated. History expiration is disabled."
        )
    if bool(args.tls_cert) != bool(args.tls_key):
        parser.error("--tls-cert and --tls-key are both required to enable TLS")
    if (args.task_stall_after is None) != (args.task_reminder_interval is None):
        parser.error(
            "--task-stall-after and --task-reminder-interval are both required"
        )
    if args.record_access_decisions and args.reconciliation_ledger is None:
        parser.error("--record-access-decisions needs --reconciliation-ledger")
    host = "127.0.0.1" if args.host.lower() == "localhost" else args.host
    if not _loopback(host) and not args.tls_cert:
        parser.error("Non-loopback listeners require TLS")
    storage_close = _StorageClose()
    try:
        setup = _require_windows_database(
            args.db, args.private_archive_dir, allow_create=True
        )
        gateway = _compose(
            args.db,
            _enrollment_keys(),
            task_stall_after=args.task_stall_after,
            task_reminder_interval=args.task_reminder_interval,
            liveness=LivenessPolicy(
                enabled=args.liveness,
                reply_after=args.liveness_reply_after,
                check_grace=args.liveness_check_grace,
                idle_after=args.liveness_idle_after,
                idle_grace=args.liveness_idle_grace,
                alert_interval=args.liveness_alert_interval,
            ),
            leadership_deaf_grace=args.leadership_deaf_grace,
            allow_private_room_creation=args.allow_private_rooms,
            allow_room_hiding=args.allow_room_hiding,
            record_access_decisions=args.record_access_decisions,
            private_archive_dir=args.private_archive_dir,
            reconciliation_ledger_path=args.reconciliation_ledger,
            setup=setup,
            storage_close=storage_close,
        )
    except (ValueError, CollaborationError, PrivatePathError) as exc:
        parser.error(str(exc))
    config = uvicorn.Config(
        gateway.app,
        host=host,
        port=args.port,
        ssl_certfile=args.tls_cert,
        ssl_keyfile=args.tls_key,
        timeout_keep_alive=IDLE_CONNECTION_SECONDS,
        timeout_graceful_shutdown=5,
        # Polling Clients would fill the host's disk with one line per request (#719).
        access_log=False,
    )
    _run(_Server(config, gateway, storage_close=storage_close))


if __name__ == "__main__":
    main()
