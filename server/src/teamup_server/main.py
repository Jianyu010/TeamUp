"""Production composition root for the TeamUp server."""

import argparse
import json
import logging
import os
import socket
import sys
from collections.abc import AsyncIterator, Generator, Iterator, Mapping
from contextlib import asynccontextmanager, contextmanager, nullcontext
from datetime import timedelta
from ipaddress import ip_address
from pathlib import Path
from threading import Thread
from typing import Any

import uvicorn
from fastapi import FastAPI

from . import account_cli, ledger_repair
from .admin_updates import ServerUpdateSocket
from .collaboration import Collaboration, CollaborationError
from .gateway import Gateway
from .host_observations import HostObservations
from .http_limits import IDLE_CONNECTION_SECONDS
from .liveness import LivenessPolicy
from .maintenance import MAINTENANCE_CADENCE, STORAGE_RETRY_CADENCE, Maintenance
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
_STORAGE_NOT_RELEASED = 5  # The exit code, fixed by windows-server-storage-proposal.md.
_EMPTY_LEDGER_WARNING = (
    "Warning: the reconciliation ledger is empty. This database holds no hidden room, because none was "
    "made yet or all were purged, so it cannot show whether a ledger was lost. If it was, the decisions made after the backup are lost too: accounts "
    "that were disabled, memberships that ended, invitations that were revoked, and "
    "private rooms that were closed are back, and hidden rooms made since are missing. If this deployment "
    "had a ledger, find it and restore the backup again before the Server starts."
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
    private_archive_dir: str | Path | None = None,
    private_archive_destination: str | None = None,
    private_archive_policy_summary: str | None = None,
    ordinary_backup_summary: str | None = None,
    reconciliation_ledger_path: Path | None = None,
    setup: dict | None = None,
    storage_close: _StorageClose | None = None,
) -> Gateway:
    storage_close = storage_close if storage_close is not None else _StorageClose()
    if setup is None:
        archive = Path(private_archive_dir) if private_archive_dir is not None else None
        setup = _require_windows_database(Path(db_path), archive, allow_create=True)
    collaboration = Collaboration(
        db_path,
        enrollment_keys,
        task_stall_after=task_stall_after,
        task_reminder_interval=task_reminder_interval,
        leadership_deaf_grace=leadership_deaf_grace,
        clock=clock,
        liveness=liveness,
        allow_private_room_creation=allow_private_room_creation,
        private_archive_dir=private_archive_dir,
        private_archive_destination=private_archive_destination,
        private_archive_policy_summary=private_archive_policy_summary,
        ordinary_backup_summary=ordinary_backup_summary,
        reconciliation_ledger_path=reconciliation_ledger_path,
        storage_guard=_storage_guard(setup),
        allow_create=bool(setup.get("allow_create")),
    )
    period = (
        min(
            task_stall_after,
            task_reminder_interval,
            _TRACER_MAX_PERIOD_SECONDS,
        )
        if task_stall_after is not None and task_reminder_interval is not None
        else None
    )
    runner_socket = os.environ.get("TEAMUP_SERVER_UPDATE_SOCKET")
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

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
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
                Maintenance(collaboration.retry_storage, STORAGE_RETRY_CADENCE)
                if maintenance_cadence is not None
                else nullcontext(),
            ):
                async with gateway_lifespan(app):
                    yield
        finally:
            gateway.stopped()  # Before the storage, which can take long to close.
            # The release itself has no limit, so a hang must not hang the stop.
            # Close in a daemon thread and wait a fixed time for it; the exit
            # code then comes from the core's public storage_released().
            storage_close.started = True
            closer = Thread(
                target=collaboration.close,
                kwargs={"timeout": _STORAGE_CLOSE_TIMEOUT_SECONDS},
                name="teamup-storage-close",
                daemon=True,
            )
            closer.start()
            closer.join(_STORAGE_CLOSE_WAIT_SECONDS)

    gateway.app.router.lifespan_context = lifespan
    return gateway


class _Server(uvicorn.Server):
    def __init__(
        self, config: uvicorn.Config, gateway: Gateway, *, storage_close: _StorageClose
    ):
        super().__init__(config)
        self._gateway = gateway
        self._collaboration: Any = getattr(gateway, "_collaboration", None)
        self._storage_close = storage_close

    @contextmanager
    def capture_signals(self) -> Generator[None, None, None]:
        with super().capture_signals():
            yield
            # Here, because uvicorn raises the stop signal again when this block ends,
            # and the default handler would end the process with the signal instead.
            if self._storage_close.started and not self._collaboration.storage_released():
                _LOGGER.error("The storage was not released, so the Server exits with code %d",
                              _STORAGE_NOT_RELEASED)
                raise SystemExit(_STORAGE_NOT_RELEASED)

    async def shutdown(self, sockets: list[socket.socket] | None = None) -> None:
        self._gateway.stop()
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
            for suffix in ("-wal", "-shm", "-journal"):
                if os.path.lexists(db.parent / f"{db.name}{suffix}"):
                    raise ValueError("private_path_sidecar")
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
            if db.exists():
                raise ValueError("private_path_identity_changed")
            if not _consume_marker(db.parent):
                raise ValueError("private_path_marker_missing")
            identities["allow_create"] = True
        else:
            _consume_marker(db.parent)
    except PrivatePathError as exc:
        raise ValueError(exc.category) from None
    return identities


def _storage_guard(setup: dict):
    if sys.platform != "win32":
        return None
    return WindowsStorageGuard(
        expected_identity=setup.get("db"),
        expect_absent=bool(setup.get("allow_create")),
    )


@contextmanager
def _offline_core(
    db_path: Path, setup: dict, *, ledger: Path | None = None
) -> Iterator[Collaboration]:
    """Open the database for one command, which exits with 5 if it cannot be released."""
    core = Collaboration(
        db_path, {},
        storage_guard=_storage_guard(setup),
        allow_create=bool(setup.get("allow_create")),
        reconciliation_ledger_path=ledger,
    )
    try:
        yield core
    finally:
        released = core.close()
    if not released:
        raise SystemExit(5)


def main() -> None:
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
                    marker.touch(exist_ok=False)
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
        args = parser.parse_args(sys.argv[2:])
        if not args.db.is_file():
            parser.error("--db must point to the existing restored database")
        try:
            setup = _require_windows_database(args.db)
            with _offline_core(args.db, setup) as core:
                summary = core.reconcile_restored_database(
                    ledger_path=args.ledger,
                    require_ledger=True,
                )
                print(json.dumps(summary))
                if not summary["ledger_entries_applied"]:
                    print(_EMPTY_LEDGER_WARNING, file=sys.stderr)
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
            with _offline_core(args.db, setup, ledger=args.ledger) as core:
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
    try:
        _Server(config, gateway, storage_close=storage_close).run()
    except SystemExit as stop:
        if stop.code == _STORAGE_NOT_RELEASED:
            # An ordinary exit would first wait for the request thread that is still
            # stuck in the storage. The signal did not wait for it either.
            os._exit(_STORAGE_NOT_RELEASED)
        raise


if __name__ == "__main__":
    main()
