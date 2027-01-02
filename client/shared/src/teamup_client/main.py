"""Composition and command-line entry points for TeamUp Client."""

import argparse
import asyncio
import getpass
import json
import os
import re
import secrets
import signal
import sqlite3
import stat
import sys
import time
import traceback
import warnings
from contextlib import (
    AsyncExitStack,
    ExitStack,
    nullcontext,
    suppress,
)
from dataclasses import replace
from functools import partial
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

import teamup_harnesses
from teamup_harnesses import drivers
from teamup_harnesses.antigravity import default_antigravity_command
from teamup_harnesses.codex import default_codex_command
from teamup_harnesses.dsh import default_dsh_state
from teamup_harnesses.kimi import default_kimi_state
from teamup_harnesses.workers import discover, run_turn
from teamup_harnesses.zcode import default_zcode_state

from . import _dsh_setup, _headless_renewal, _hidden_rooms
from ._bindings import BindingManager, server_moved
from ._config import (
    ConfigError,
    append_install,
    append_receiver,
    canonical_profile_path,
    create_managed_profile,
    locked_config,
    managed_profile,
    owner_key,
    read_config,
    read_locked_profile,
    require_workspace_destination,
    save_account_token,
    write_dsh_pin,
)
from ._connection import Connection, SSHProvider, SSHSettings, TransportError
from ._console import ConsoleSession, desktop_console, serve_console
from ._console_cache import forget_saved_room, open_console_cache, open_sign_outs
from ._console_data import ConsoleReader
from ._coordinator import Coordinator
from ._daemon import handle
from ._delivery import DeliveryManager
from ._desktop import DesktopNotifier, default_command, default_dm_command
from ._inbox import InboxWatcher
from ._ipc_operations import OWNER_OPERATIONS, valid_params
from ._local import (
    EndpointInUse,
    LocalError,
    listen,
    server_socket_refusal,
    stop_request,
    stop_requested,
)
from ._login import login, sign_in_profile
from ._notice_output import NoticeOutput
from ._notices import open_store
from ._personal import EXIT_STATUS, UNAVAILABLE, PersonalServer
from ._protocol import decode_json, is_string, is_uuid
from ._room_commands import RoomCommands
from ._room_store import open_room_store
from ._room_sync import RoomSync
from ._session_hook import authorize_antigravity, register_session
from ._session_lifecycle import SessionLifecycle
from ._upstream import WorkspaceRenewal, connect, console_account_owner
from ._worker_manager import STATUS_WAIT_SECONDS, WorkerManager
from ._worker_policy import KINDS, RECEIVER, authorize_workers, receive
from ._workers import Supervisor, clean_answers, worker_history
from .ipc import ClientError, call, message_control
from .providers.native import NativeInbox, NativeSender, NativeWatcher


def build_coordinator(
    config, upstream, notices, notice_output, notifier, drivers, *,
    signed_in_console=False, open_console=None, transport_ready=None, clock=time.time,
    dsh_connect=None, dsh_state_reader=None, workers=None, read_worker_history=None,
    worker_manager=None, console_mode=False, can_quit=False,
):
    if workers is not None:
        drivers = {**drivers, "managed-worker": workers}
    bindings = BindingManager(
        config, upstream, notices, notifier, drivers, signed_in_console=signed_in_console, console_mode=console_mode,
        dsh_connect=dsh_connect,
        dsh_state_reader=dsh_state_reader,
        worker_history=read_worker_history,
    )
    delivery = DeliveryManager(
        bindings, upstream, notices, notice_output, notifier, drivers,
        transport_ready=transport_ready, clock=clock,
    )
    inbox = InboxWatcher(delivery, notices, notice_output, notifier, clock)
    lifecycle = SessionLifecycle(bindings, upstream, notices)
    coordinator = Coordinator(
        bindings, delivery, inbox, lifecycle, upstream, notices, open_console=open_console,
        sender=NativeSender, watcher=partial(NativeWatcher, upstream), inbox_reader=NativeInbox,
        review_worker=workers.review if workers is not None else None,
        worker_manager=worker_manager, profile_path=getattr(config, "profile_path", None), can_quit=can_quit,
    )
    bindings.set_lifecycle_callbacks(
        start_session=coordinator.start_session, stop_session=coordinator.stop_session,
        invalidate_binding=coordinator.invalidate_binding, invalidate_rooms=coordinator.invalidate_rooms,
        pre_unbind=delivery.prepare_unbind, sync_retirement=lifecycle.sync_retirement,
    )
    bindings.subscribe_transitions(delivery.on_binding_transition)
    return coordinator


def _dsh_connect_hook(path, socket_path):
    """The one in-process writer of the DSH pin, used when a DSH session connects."""

    def hook():
        try:
            config, data, contents = read_locked_profile(path, socket_path, load_trust=False)
        except ConfigError:
            # A transient read failure keeps the last known value.
            return False, None
        if config.dsh_state is not None:
            if config.dsh_state == "" and config.dsh_state_pinned is not None:
                write_dsh_pin(path, data, contents, pinned=None, migrated=True)
            return True, config.dsh_state
        resolved = default_dsh_state()
        if resolved and resolved != config.dsh_state_pinned:
            write_dsh_pin(path, data, contents, pinned=resolved, migrated=True)
        return True, None

    return hook


def _dsh_state_reader(path):
    """Read the profile's explicit dsh_state for binding status.

    Uses the documented lock-free load, so no wake_readiness call takes the
    profile endpoint lock or contends with the connect writer.
    """

    def read():
        return read_config(path, load_trust=False).dsh_state

    return read


def _migrate_dsh_pin(path, config, data, contents):
    """Resolve and pin the DSH state path once, and record that it never repeats."""
    if (
        config.dsh_state is not None
        or config.dsh_state_pinned is not None
        or config.dsh_pin_migrated
    ):
        return config
    resolved = default_dsh_state()
    write_dsh_pin(path, data, contents, pinned=resolved or None, migrated=True)
    return read_config(path)


async def _activate_client(
    runtime, config, open_desktop, *, signed_in_console=False, transport_ready=None,
    renewal_secret: str | None = None, headless_secret: str | None = None, profile_path=None,
    personal=None, worker_policy=None, worker_manager=None, console_mode=False, can_quit=False,
):
    async with AsyncExitStack() as startup:
        upstream = await startup.enter_async_context(connect(
            config, transport_ready=transport_ready, **({"personal": personal} if personal else {}),
        ))
        if headless_secret is not None and config.account_token is not None:
            await startup.enter_async_context(_headless_renewal.renewing(
                WorkspaceRenewal(upstream, config.account_token, headless_secret, required=True)
            ))
        notices = startup.enter_context(open_store(config.socket_path))
        room_store = startup.enter_context(open_room_store(config.socket_path))
        command = config.notify_command
        notifier = (
            DesktopNotifier(default_command(), dm_command=default_dm_command())
            if command is None else DesktopNotifier(command)
        )
        codex = config.codex_command
        kimi = config.kimi_state
        antigravity = config.antigravity_command
        dsh = config.dsh_state if config.dsh_state is not None else config.dsh_state_pinned

        async def open_console(profile):
            # A headless Client with a saved account token is session-checked
            # even though its Console has no sign-in callback (#675).
            return await open_desktop(
                profile, reader, remember_scope=config.remember_scope,
                # A personal Server's session cannot end, so no Console asks to sign in again.
                account_checked=config.account_token is not None and personal is None,
            )

        workers = Supervisor(config, worker_policy, run_turn) if worker_policy else None
        if worker_manager is not None:
            # The status counts the turns this activation's Supervisor runs (step 1: today's policy).
            worker_manager.running_turns = None if workers is None else workers.running_turns
        coordinator = build_coordinator(
            config,
            upstream,
            notices,
            NoticeOutput(),
            notifier,
            drivers(
                default_codex_command() if codex is None else codex,
                default_kimi_state() if kimi is None else kimi,
                default_antigravity_command() if antigravity is None else antigravity,
                dsh or "",
                codex_queue_tracking=config.codex_queue_tracking,
                codex_homes=config.codex_homes,
                zcode_state=default_zcode_state() if config.zcode_state is None else config.zcode_state,
            ),
            workers=workers,
            read_worker_history=partial(worker_history, config.socket_path),
            worker_manager=worker_manager,
            signed_in_console=signed_in_console, console_mode=console_mode,
            open_console=open_console, can_quit=can_quit,
            transport_ready=transport_ready,
            dsh_connect=(
                _dsh_connect_hook(profile_path, config.socket_path)
                if profile_path is not None
                else None
            ),
            dsh_state_reader=(
                _dsh_state_reader(profile_path) if profile_path is not None else None
            ),
        )
        startup.push_async_callback(coordinator.delivery.close)
        room_sync = RoomSync(
            room_store, coordinator.confirmed_binding, coordinator.binding_current,
        )
        coordinator.set_room_invalidator(room_sync.invalidate)
        coordinator.set_saved_room_eraser(partial(forget_saved_room, config.socket_path))
        commands = RoomCommands(room_store, upstream.request, coordinator.binding_current, coordinator.bindings.may_mark_chat)
        coordinator.set_room_commands(commands)
        await coordinator.verify_console_bindings()
        renewal = (
            WorkspaceRenewal(upstream, config.account_token, renewal_secret)
            if config.account_token is not None and renewal_secret is not None else None
        )
        def version_scope() -> tuple[str | None, str | None]:
            # Read the active profile on every call so a profile switch changes the scope.
            profile = coordinator.bindings.server_profile
            return profile, room_sync.current_generation(profile)

        reader = ConsoleReader(
            coordinator.console_sessions, upstream.request, coordinator, room_sync=room_sync,
            launcher_warning=coordinator.bindings.launcher_warning,
            wake_unconfirmed=coordinator.console_wake_unconfirmed,
            renew_account=renewal.check if renewal is not None else None,
            version_scope=version_scope,
            # The explicit private-path source behind binding_status.secure_private.
            secure_private=coordinator.console_secure_private,
        )
        await startup.enter_async_context(
            listen(config.socket_path, partial(handle, coordinator=coordinator))
        )
        deferred = await clean_answers(config.socket_path, commands, defer_locked=workers is not None)
        await startup.enter_async_context(coordinator.watching_inboxes())
        if workers is not None:
            bindings = coordinator.bindings

            def pending_message(identity, member, room):
                bindings.require_session_binding(identity)
                binding = bindings.binding_snapshot(bindings.sessions[identity])
                if binding.member_id != member:
                    return None
                return commands.pending_message(binding, room)

            await startup.enter_async_context(workers.running(
                bindings.wake_allowed, bindings.worker_actor, commands, pending_message,
                claim_leases=bindings.claim_worker_leases, deferred=deferred,
            ))
        runtime.push_async_exit(startup.pop_all())
        return reader


class _NoPersonalServer(ConfigError):
    """The first start found no personal Server, so there is no session yet."""

    def __init__(self, code):
        super().__init__(f"The personal Server did not start ({code})")
        self.status = EXIT_STATUS.get(code, EXIT_STATUS[UNAVAILABLE])


async def _personal_session(path, config, personal, stop):
    """The profile with the local owner's session, saved if it is a new one."""
    token = await personal.signed_in(stop=stop)
    if token is None and stop.is_set():
        return config
    if token is None:
        raise _NoPersonalServer(personal.error or UNAVAILABLE)
    if token == config.account_token:
        return config
    save_account_token(path, *read_locked_profile(path, config.socket_path), token)
    return replace(config, account_token=token)


def _sign_out_profile(path, config):
    identity = f"{path}\0{config.server_url}\0{config.server_socket or ''}"
    return sha256(identity.encode()).hexdigest()


async def _serve(path, *, console=False, desktop=False, ssh_provider=None, allow_stop_for_update=False,
                 worker_policy=None):
    if worker_policy and console:
        raise ConfigError("Use --worker-policy with a headless Client")
    stop = asyncio.Event()
    updating = False
    # One worker manager for this start of the Client, whatever rooms do (managed-workers.md).
    manager = WorkerManager()

    def finish_update():
        nonlocal updating
        updating = True
        stop.set()

    loop = asyncio.get_running_loop()
    previous_signals = {}
    if sys.platform == "win32":
        def _request_stop(_signum, _frame):
            loop.call_soon_threadsafe(stop.set)

        for sig in (signal.SIGINT, signal.SIGTERM):
            with suppress(OSError, ValueError):
                previous_signals[sig] = signal.getsignal(sig)
                signal.signal(sig, _request_stop)
    else:
        loop.add_signal_handler(signal.SIGTERM, stop.set)
    try:
        path = canonical_profile_path(path)
        with ExitStack() as profile_lock:
            config, data, contents = profile_lock.enter_context(
                locked_config(path, remove_stale_socket=True)
            )
            config = _migrate_dsh_pin(path, config, data, contents)
            # One left for a Client that is gone (#577).
            stop_request(config.socket_path).unlink(missing_ok=True)
            refusal = server_socket_refusal(config.server_socket, managed=config.managed_ssh is not None)
            if refusal is not None:
                print(refusal, file=sys.stderr, flush=True)
            # What `GET /api/destination` reports (#573). While the Console holds or
            # shows a Workspace: the destination of the profile that Workspace uses,
            # replaced only by a sign-in that succeeds. With none: the profile as it
            # is now, read the way sign-in reads it, or nothing when it cannot be read.
            served_destination = [config.destination]
            # Private: tells apart two destinations that are not fit to show.
            served_key = [config.destination_key]

            def current_destination():
                try:
                    return read_locked_profile(path, config.socket_path, load_trust=False)[0].destination
                except (ConfigError, OSError, ValueError):
                    return None

            personal = None
            async with AsyncExitStack() as runtime, desktop_console(
                str(path), lambda: served_destination[0], current_destination,
                lambda: None if personal is None else personal.problem,
            ) as open_desktop:
                asked = asyncio.create_task(stop_requested(config.socket_path))
                asked.add_done_callback(lambda task: task.cancelled() or stop.set())
                runtime.callback(asked.cancel)
                connection = None
                if config.managed_ssh is not None:
                    if not console or ssh_provider is None or not ssh_provider.is_absolute():
                        raise ConfigError("Open TeamUp.app to start this managed SSH profile")
                    transport = SSHProvider(ssh_provider, config.server_socket, config.managed_ssh)
                    connection = await runtime.enter_async_context(Connection(
                        config.socket_path.with_name(config.socket_path.name + ".connection.intent"), transport,
                    ))
                transport_ready = connection.available if connection is not None else None
                if config.personal_server is not None:
                    personal = await runtime.enter_async_context(PersonalServer(
                        config.personal_server, config.account_token, adopt=True,
                        log=config.socket_path.with_name(config.socket_path.name + ".personal-server.log"),
                    ))
                    config = await _personal_session(path, config, personal, stop)
                    if stop.is_set():
                        return
                    transport_ready = personal.available
                activation = await runtime.enter_async_context(AsyncExitStack())
                offline_cache = (
                    runtime.enter_context(open_console_cache(config.socket_path))
                    if desktop and config.enrollment_key is None and config.remember_scope is not None
                    else None
                )
                if offline_cache is not None:
                    offline_cache.bind_profile(config.account_token)
                needs_login = console and config.enrollment_key is None and personal is None
                sign_outs = (
                    runtime.enter_context(open_sign_outs(config.socket_path, _sign_out_profile(path, config)))
                    if needs_login and offline_cache is None else None
                )

                async def verify_saved_account():
                    async with connect(config, transport_ready=transport_ready) as upstream:
                        await console_account_owner(
                            upstream.request, config.account_token, include_session_status=True,
                        )

                async def sign_in(username, password, remember_scope, workspace_destination=None):
                    profile = read_locked_profile(path, config.socket_path)
                    if remember_scope is not None and profile[0].remember_scope != remember_scope:
                        raise ConfigError("Server transport changed before sign-in")
                    if connection is not None and profile[0].remember_scope != config.remember_scope:
                        raise ConfigError("Server transport changed before sign-in")
                    # The Console holds a Workspace: its sign-in goes to that Workspace's
                    # Server or nowhere. The file was edited under a running Client;
                    # a restart loads the edited profile (#573). The two guards above
                    # are older and run first, as before.
                    require_workspace_destination(profile[0], workspace_destination, served_key[0])
                    async with connect(profile[0], transport_ready=transport_ready) as upstream:
                        if offline_cache is not None:
                            async with AsyncExitStack() as replacement:
                                reader = owner = renewal_secret = None

                                async def authenticate(username, password):
                                    nonlocal renewal_secret
                                    if profile[0].remember_scope is None:
                                        return await upstream.login(username, password)
                                    token, renewal_secret = await upstream.login_workspace(username, password)
                                    return token

                                async def prepare(updated):
                                    nonlocal reader, owner
                                    owner = await console_account_owner(
                                        upstream.request, updated.account_token, include_session_status=True,
                                    )
                                    await activation.aclose()
                                    reader = await _activate_client(
                                        replacement, updated, open_desktop, signed_in_console=True,
                                        transport_ready=transport_ready, renewal_secret=renewal_secret,
                                        profile_path=path, worker_manager=manager, can_quit=allow_stop_for_update,
                                    )

                                updated = await sign_in_profile(
                                    path, profile, authenticate, username, password, prepare=prepare,
                                )
                                activation.push_async_exit(replacement.pop_all())
                                served_destination[0] = updated.destination
                                served_key[0] = updated.destination_key
                                return reader, updated.remember_scope, updated.account_token, owner
                        updated = await sign_in_profile(path, profile, upstream.login, username, password)
                    await activation.aclose()
                    if sign_outs is not None:
                        sign_outs.profile = _sign_out_profile(path, updated)
                    # An attached Console shares this sign-in, so both end and resume together.
                    attach = open_desktop if desktop else partial(open_desktop, session=session)
                    reader = await _activate_client(
                        activation, updated, attach, signed_in_console=True,
                        transport_ready=transport_ready, profile_path=path, worker_manager=manager, can_quit=allow_stop_for_update,
                    )
                    served_destination[0] = updated.destination
                    served_key[0] = updated.destination_key
                    return reader, updated.remember_scope

                reader = None if needs_login else await _activate_client(
                    activation, config, open_desktop, transport_ready=transport_ready, console_mode=console,
                    headless_secret=None if console else _headless_renewal.load_secret(path, config),
                    profile_path=path, personal=personal, worker_manager=manager, can_quit=allow_stop_for_update,
                    **({"worker_policy": worker_policy} if worker_policy else {}),
                )
                if desktop:
                    endpoint = await open_desktop(
                        str(path), reader, sign_in=sign_in if needs_login else None,
                        remember_scope=config.remember_scope, offline_cache=offline_cache,
                        verify_saved_account=verify_saved_account if config.account_token else None,
                        managed_connection=connection,
                        finish_update=finish_update if allow_stop_for_update else None,
                        sign_outs=sign_outs,
                    )
                    print(endpoint, flush=True)
                    await stop.wait()
                    if updating:
                        # Endpoint disappearance acknowledges cleanup and lock release.
                        await runtime.aclose()
                        profile_lock.close()
                    return
                session = ConsoleSession(
                    reader, sign_in if needs_login else None, config.remember_scope, sign_outs=sign_outs,
                    destination=lambda: served_destination[0], current_destination=current_destination,
                    personal_failure=lambda: None if personal is None else personal.problem,
                )
                viewer = (
                    serve_console(
                        reader,
                        session=session,
                        port=config.console_port,
                    )
                    if console
                    else nullcontext()
                )
                async with viewer as console_url:
                    if console_url:
                        print(console_url, flush=True)
                    await stop.wait()
    finally:
        if sys.platform == "win32":
            for sig, handler in previous_signals.items():
                with suppress(OSError, ValueError):
                    signal.signal(sig, handler)
        else:
            loop.remove_signal_handler(signal.SIGTERM)


async def _setup_managed_connection(path, provider, host, port):
    if sys.platform == "win32" or not provider.is_absolute():
        raise ConfigError("Managed SSH requires the macOS desktop provider")
    if os.path.lexists(path):
        raise ConfigError("The selected TeamUp profile already exists")
    data = managed_profile(path, host, port)
    settings = SSHSettings.parse(data["managed_ssh"])
    try:
        with TemporaryDirectory(prefix="teamup-setup-", dir="/tmp") as directory:
            transport = SSHProvider(provider, Path(directory) / "server.sock", settings)
            async with transport.open():
                pass
    except TransportError as error:
        print(json.dumps({"state": "setup_required", "intent": "disconnected", "error": error.code}))
        return 0
    create_managed_profile(path, host, port)
    return 0


async def _console_endpoint(path):
    mode = os.fstat(sys.stdout.fileno()).st_mode
    if not (stat.S_ISFIFO(mode) or stat.S_ISSOCK(mode)):
        raise ConfigError("The Console endpoint must be sent over a private pipe")
    path = canonical_profile_path(path)
    config = read_config(path)
    key = owner_key(config)
    if key is None:
        raise ConfigError("Console attachment requires a Client owner credential")
    try:
        result = await call(config.socket_path, key, "console_open", {"profile": str(path)})
    except ClientError as error:
        if error.code == "invalid_request" and error.message == "Invalid owner method or parameters":
            return 3  # Older Clients reject the unknown owner method.
        raise
    endpoint = result.get("endpoint")
    if not isinstance(endpoint, str):
        raise ClientError("unavailable", "The running Client did not return a Console endpoint")
    print(endpoint, flush=True)
    return 0


def _status_reference():
    try:
        if sys.stdin.isatty():
            with warnings.catch_warnings():
                warnings.simplefilter("error", getpass.GetPassWarning)
                ref = getpass.getpass("Operation reference: ")
        else:
            raw = sys.stdin.read(513)
            value = decode_json(raw.encode("utf-8")) if len(raw) <= 512 else None
            ref = value["operation_ref"] if isinstance(value, dict) and set(value) == {"operation_ref"} else None
    except (EOFError, ValueError, OSError, getpass.GetPassWarning):
        ref = None
    if not is_uuid(ref):
        raise ClientError("invalid_request", "Provide one operation reference")
    return {"operation_ref": ref}


async def _owner(args):
    if args.command == "sessions" and args.decision == "messages":
        if is_uuid(args.member) and args.harness_instance_id is None and args.session_key is None:
            selector = {"member_id": args.member}
        elif args.member is None and all(is_string(part, limit=128) for part in (
            args.harness_instance_id, args.session_key
        )):
            selector = {"harness_instance_id": args.harness_instance_id, "session_key": args.session_key}
        else:
            raise ClientError("invalid_request", "Select one binding or one member")
    if args.config.is_dir():
        raise ConfigError("--config must name a Client profile file, not a directory")
    config = read_config(args.config)
    socket_path, key = config.socket_path, owner_key(config)
    if key is None:
        raise ConfigError("Owner commands need account_token or enrollment_key")
    if args.command == "sessions" and args.decision == "message-status":
        return await message_control(call, socket_path, key, "message_status", _status_reference())
    if args.command == "sessions" and args.decision == "messages":
        return await message_control(call, socket_path, key, "messages", selector)
    if args.command == "wake":
        method, params = (
            "set_wake",
            {
                "harness_instance_id": args.harness_instance_id,
                "session_key": args.session_key,
                "rooms": args.rooms,
                "senders": args.senders,
            },
        )
    elif args.command == "dm-wake":
        method, params = "set_dm_wake", {
            "harness_instance_id": args.harness_instance_id,
            "session_key": args.session_key,
            "senders": args.senders,
        }
        if args.all_senders:
            params["all_senders"] = True
    elif args.decision is None:
        report = await call(socket_path, key, "sessions", {})
        try:
            origins = await call(socket_path, key, "session_origins", {})
        except ClientError:
            origins = {"sessions": []}
        by_session = {
            (item["harness_instance_id"], item["session_key"]): item
            for item in origins["sessions"]
        }
        for row in report["sessions"]:
            current = by_session.get((row["harness_instance_id"], row["session_key"]), {})
            kind = current.get("origin")
            row["origin"] = kind if kind in ("normal", "worker", "unknown") else "can't be read"
            if current.get("binding_pinned"):
                row["binding_pinned"] = True
        return report
    else:
        if args.session_key is None:
            raise ConfigError("Name the harness instance and session")
        params = {
            "harness_instance_id": args.harness_instance_id,
            "session_key": args.session_key,
        }
        if args.decision == "leave":
            if not is_uuid(args.room_id):
                raise ConfigError("Name the room to leave using its UUID")
            method = "leave_session_room"
            params["room_id"] = args.room_id
        elif args.decision == "bind":
            if not is_uuid(args.member_id):
                raise ConfigError("Name the member to bind using its UUID")
            method = "bind_session"
            params.update(member_id=args.member_id, force=args.force, connect_wake=not args.no_wake,
                          owner_override=args.force_cooldown)
        elif args.decision == "release":
            method = "release_session"
            params["owner_override"] = args.force_cooldown
            try:
                server = (await call(socket_path, key, "server_address", {}))["server"]
            except ClientError as error:
                if error.code != "invalid_request":
                    raise
                server = "unknown, because the running Client is older than this command"
            print(f"Server: {server}", file=sys.stderr, flush=True)
            if args.discard_credential:
                params["discard_credential"] = True
            try:
                return await call(socket_path, key, method, params)
            except ClientError as error:
                if error.code != "confirmation_required" or not _can_prompt():
                    raise
                print(error.message, file=sys.stderr, flush=True)
                print("Delete the credential? Type yes to go on: ", end="", file=sys.stderr, flush=True)
                if sys.stdin.readline().strip().lower() != "yes":
                    raise
                params["discard_credential"] = True
        elif args.decision == "retire":
            method = "retire_session"
        else:
            method = "decide_session"
            params["state"] = {"approve": "approved", "reject": "rejected"}[args.decision]
            if args.decision == "approve" and _can_prompt():
                report = await call(socket_path, key, "sessions", {})
                ordinary = report.get("worker_history_unavailable") is True
                if ordinary:
                    print("Worker history is unavailable. This approval will carry no proof.", file=sys.stderr)
                who = f"{args.harness_instance_id} {args.session_key}"
                question = f"Approve {who}?" if ordinary else f"Approve {who} as your own session?"
                if not _asks(question):
                    return {"approved": False}
                if not ordinary:
                    params["owner_decision"] = True
    try:
        if method == "decide_session" and params["state"] == "approved" and params.get("owner_decision") is True:
            return await _approve_own_session(socket_path, key, params)
        result = await call(socket_path, key, method, params)
    except ClientError as error:
        if method == "decide_session" and params["state"] == "approved" and error.code == "unavailable":
            raise ClientError("unavailable", f"{error.message} Check sessions and run the command again.") from None
        raise
    if method == "decide_session" and params["state"] == "approved" and not _can_prompt():
        print("Approved without a terminal. This records no proof of an owner decision.", file=sys.stderr)
    return result


async def _worker_status(args):
    """`teamup-client workers status`: the owner's read-only status over the owner interface."""
    if args.config.is_dir():
        raise ConfigError("--config must name a Client profile file, not a directory")
    config = read_config(args.config)
    key = owner_key(config)
    if key is None:
        raise ConfigError("Owner commands need account_token or enrollment_key")
    try:
        # "Bounded waits": at most one second, and an unanswered status is unavailable, never zero.
        async with asyncio.timeout(STATUS_WAIT_SECONDS):
            return await call(config.socket_path, key, "worker_status", {})
    except TimeoutError:
        raise ClientError("worker_manager_unavailable", "The worker manager did not answer in time") from None
    except ClientError as error:
        if error.code == "invalid_request" and error.message == "Invalid owner method or parameters":
            # An older Client that is already running stays as it is; nobody restarts it.
            raise ClientError(
                "unsupported_capability",
                "The running TeamUp Client does not know this status. It may be older than this "
                "command: update it.",
            ) from None
        raise


async def _approve_own_session(socket_path, key, params):
    try:
        return await call(socket_path, key, "decide_session", params)
    except ClientError as error:
        # An older Client refuses the extra field before writing. Never
        # offer a second send for a malformed request or an uncertain outcome.
        if error.code != "invalid_request" or not valid_params(OWNER_OPERATIONS["decide_session"], params):
            raise
    print("The running TeamUp Client is older and cannot record proof of an owner decision.", file=sys.stderr)
    who = f"{params['harness_instance_id']} {params['session_key']}"
    if not _can_prompt() or not _asks(f"Approve {who} without proof?"):
        return {"approved": False}
    ordinary = {name: value for name, value in params.items() if name != "owner_decision"}
    return await call(socket_path, key, "decide_session", ordinary)


ORIGIN_REFUSALS = {
    "unavailable": "Worker history cannot be read. Nothing was recorded.",
    "not_found": "This Client does not know that session.",
    "conflict": "This session may not be recorded: its installation is or was set up for "
                "background workers, or it holds no member.",
    "binding_pinned": "This is a static or pinned binding, which several chats can share. "
                      "Use a session of its own.",
}


def _origin_question(kind, row, requester=None):
    """The owner's question, naming the member and the kind (member-origin.md)."""
    shown = f"{row['name']} (member {row['member_id']})" if row.get("name") else f"member {row['member_id']}"
    if kind == "worker":
        return f"Record {shown} as a background worker, given work by {requester}?"
    return f"Record {shown} as a normal session of this device?"


def _can_prompt():
    """Windows reports character devices such as NUL as terminals too."""
    try:
        if sys.stdin is None or not sys.stdin.isatty():
            return False
        if os.name != "nt":
            return True
        import ctypes
        import msvcrt
        from ctypes import wintypes

        handle = wintypes.HANDLE(msvcrt.get_osfhandle(sys.stdin.fileno()))
        mode = wintypes.DWORD()
        return bool(ctypes.windll.kernel32.GetConsoleMode(handle, ctypes.byref(mode)))
    except (AttributeError, OSError, ValueError):
        return False


def _asks(question):
    print(question, file=sys.stderr, flush=True)
    try:
        answer = sys.stdin.readline()
    except (EOFError, KeyboardInterrupt, OSError):
        return False
    return answer.strip().lower() == "yes"


async def _origin_row(socket_path, key, install, session_key):
    listing = await call(socket_path, key, "session_origins", {})
    for row in listing["sessions"]:
        if (row["harness_instance_id"], row["session_key"]) == (install, session_key):
            return row
    return None


async def _record_one(socket_path, key, row, kind, requester, *, asked):
    """Record one session. 0 when it was recorded, 1 when it was refused."""
    params = {
        "harness_instance_id": row["harness_instance_id"],
        "session_key": row["session_key"],
        "origin": kind,
        "expected_member_id": row["member_id"],
    }
    if requester is not None:
        params["requester_member_id"] = requester
    try:
        answer = await call(socket_path, key, "record_session_origin", params)
    except ClientError as error:
        named = f"{row['harness_instance_id']} {row['session_key']}"
        print(f"{named} (requested member {row['member_id']}): {error.code}: {error.message}",
              file=sys.stderr, flush=True)
        if error.code == "conflict" and asked:
            # A conflict alone never leads to a second question: only another, eligible
            # member of this session may be asked about, and only once in this run.
            again = await _origin_row(socket_path, key, row["harness_instance_id"], row["session_key"])
            if (
                again is not None
                and again["eligible"]
                and again["member_id"] is not None
                and again["member_id"] != row["member_id"]
                and _asks(_origin_question(kind, again, requester))
            ):
                return await _record_one(socket_path, key, again, kind, requester, asked=False)
        return 1
    print(json.dumps(answer, ensure_ascii=False, indent=2), flush=True)
    return 0


async def _record_origin(args):
    """`teamup-client sessions origin`: the owner's one-time call, after a question."""
    if args.config.is_dir():
        raise ConfigError("--config must name a Client profile file, not a directory")
    config = read_config(args.config)
    socket_path, key = config.socket_path, owner_key(config)
    if key is None:
        raise ConfigError("Owner commands need account_token or enrollment_key")
    kind = getattr(args, "origin_kind", None)
    requester = getattr(args, "requester", None)
    if (args.harness_instance_id is None) != (args.session_key is None) or (
        (args.harness_instance_id is not None) != (kind is not None)
    ):
        raise ConfigError(
            "Name the harness instance, the session and the kind, or none of them for every session"
        )
    if kind == "worker" and not requester:
        raise ConfigError("A background worker names its requester with --requester")
    if kind == "normal" and requester:
        raise ConfigError("A normal session does not name a requester")
    if kind is None and requester:
        raise ConfigError("--requester belongs to one background worker")
    if not _can_prompt():
        print(
            "No terminal to answer the question, so nothing was recorded. Run this command "
            "at a terminal to record how a member came in.",
            file=sys.stderr,
            flush=True,
        )
        return 1
    if kind is None:
        listing = await call(socket_path, key, "session_origins", {})
        wanted = [row for row in listing["sessions"] if row["eligible"]]
        if not wanted:
            print("No session of this device can be recorded as a normal session.", file=sys.stderr)
            return 0
        lines = "\n".join(f"  {row['name'] or 'member'} (member {row['member_id']})" for row in wanted)
        if not _asks(
            "Record each of these as a normal session of this device?\n" + lines + "\n"
        ):
            print("Nothing was recorded.", file=sys.stderr, flush=True)
            return 0
        failed = 0
        for row in wanted:
            failed += await _record_one(socket_path, key, row, "normal", None, asked=True)
        return 1 if failed else 0
    row = await _origin_row(socket_path, key, args.harness_instance_id, args.session_key)
    if row is None:
        print(
            f"{args.harness_instance_id} {args.session_key}: not_found: "
            "This Client does not know that session.",
            file=sys.stderr,
            flush=True,
        )
        return 1
    if row["refusal"] is not None:
        print(
            f"{row['harness_instance_id']} {row['session_key']}: {row['refusal']}: "
            f"{ORIGIN_REFUSALS[row['refusal']]}",
            file=sys.stderr,
            flush=True,
        )
        return 1
    if not _asks(_origin_question(kind, row, requester)):
        print("Nothing was recorded.", file=sys.stderr, flush=True)
        return 0
    return await _record_one(socket_path, key, row, kind, requester, asked=True)


async def _manage_member(args):
    config = read_config(args.config)
    if config.account_token is None:
        raise ConfigError("Run teamup-client login to manage members")
    if not is_uuid(args.member_id):
        raise ConfigError("Member ID must be a UUID")
    path = f"/members/{args.member_id}"
    async with connect(config) as upstream:
        if args.action == "retire":
            return await upstream.request(
                "POST", f"{path}/retire", config.account_token, member_auth=False
            )
        if args.action == "room-responsibility":
            if not is_uuid(args.room_id) or not re.fullmatch(r"[0-9a-f]{32}", args.membership_id):
                raise ConfigError("Provide the room UUID and its current membership ID")
            return await upstream.request(
                "PATCH",
                f"/rooms/{args.room_id}/members/{args.member_id}/responsibility",
                config.account_token,
                body={"membership_id": args.membership_id, "description": args.description},
                member_auth=False,
            )
        return await upstream.request(
            "PATCH",
            path,
            config.account_token,
            body={"role_description": args.role_description},
            member_auth=False,
        )


def _server_moved(args):
    with locked_config(args.config) as (config, _, _), open_store(config.socket_path) as notices:
        return server_moved(notices, config, args.source)


def _named_accounts(usernames):
    if not OWNER_OPERATIONS["create_hidden_room"].required["visible_to"](usernames):
        raise ConfigError("Name at most 50 TeamUp accounts by their sign-in usernames")
    return usernames


#: What the running Client also refuses, in words for the person who typed it.
_HIDDEN_ROOM_INPUT = {
    "harness_instance_id": "Harness instance ID must be 1 to 128 characters and not only spaces",
    "session_key": "Session ID must be 1 to 128 characters and not only spaces",
    "name": "Room name must be 1 to 200 characters and not only spaces",
}


async def _manage_hidden_room(args):
    """`teamup-client rooms` (docs/modules/room-visibility.md#callers)."""
    config = read_config(args.config)
    if args.action != "create-hidden" and not is_uuid(args.room_id):
        raise ConfigError("Room ID must be a UUID")
    if args.action in ("create-hidden", "visible-to"):
        key = owner_key(config)
        if key is None:
            raise ConfigError("Owner commands need account_token or enrollment_key")
        params = {"harness_instance_id": args.harness_instance_id, "session_key": args.session_key}
        if args.action == "visible-to":
            method = "session_room_visible_to"
            params["room_id"] = args.room_id
        else:
            method = "create_hidden_room"
            params.update(name=args.name, visible_to=_named_accounts(args.visible_to))
        rules = OWNER_OPERATIONS[method].required
        for field, problem in _HIDDEN_ROOM_INPUT.items():
            if field in params and not rules[field](params[field]):
                raise ConfigError(problem)
        try:
            return await call(config.socket_path, key, method, params)
        except ClientError as error:
            if error.code == "invalid_request" and error.message == "Invalid owner method or parameters":
                raise ClientError(
                    "unsupported_capability",
                    "The running TeamUp Client did not accept this request, and nothing was "
                    "created. It may be older than this command: update and restart it.",
                ) from None
            raise
    if config.account_token is None:
        raise ConfigError("Run teamup-client login to change who can see a room")
    method = "grant_room_visibility" if args.action == "grant" else "revoke_room_visibility"
    [username] = _named_accounts([args.username])
    if not config.secure_private:
        raise ClientError("private_transport_unavailable", "Private operations are disabled.")
    async with connect(config) as upstream:
        request = partial(upstream.request, token=config.account_token, member_auth=False)
        await _hidden_rooms.require_offered(partial(request, "GET", "/auth/capabilities"))
        path = f"/account/rooms/{args.room_id}/visible-to" + ("/revoke" if args.action == "revoke" else "")
        try:
            return await request("POST", path, body={"username": username})
        except ClientError as error:
            raise _hidden_rooms.explained(method, {}, error) from None


def _storage_failure_detail(exc: OSError | sqlite3.Error) -> str:
    """Name what failed, so an intermittent failure can be diagnosed (#620).

    Only the file's name is shown, never its folder, so the line can be
    shared without revealing local paths.
    """
    parts = [f"Cause: {type(exc).__name__}"]
    for name in ("errno", "winerror", "sqlite_errorname"):
        value = getattr(exc, name, None)
        if value is not None:
            parts.append(f"{name}={value}")
    if isinstance(exc, OSError):
        for name in ("filename", "filename2"):
            value = getattr(exc, name, None)
            if isinstance(value, (str, bytes)):
                parts.append(f"{name}={Path(os.fsdecode(value)).name}")
    # The innermost frame, plus the innermost TeamUp frame when the failure
    # happened inside the standard library (for example pathlib or sqlite3).
    frames = traceback.extract_tb(exc.__traceback__)
    own = [
        frame for frame in frames
        if any(part.startswith("teamup_") for part in Path(frame.filename).parts)
    ]
    places = []
    for frame in frames[-1:] + own[-1:]:
        place = f"in {frame.name} ({Path(frame.filename).name}:{frame.lineno})"
        if place not in places:
            places.append(place)
    parts.extend(places)
    return " ".join(parts)


class _SessionDecisionParser(argparse.ArgumentParser):
    def error(self, message):
        if self.get_default("message_control"):
            # argparse diagnostics can contain private arguments.
            raise ClientError("invalid_request", "Invalid message command arguments")
        super().error(message)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="teamup-client")
    commands = parser.add_subparsers(dest="command", required=True)
    serve = commands.add_parser("serve")
    serve.add_argument("--config", required=True, type=Path)
    serve.add_argument("--worker-policy", type=Path, help="Private local worker launch policy")
    workers = commands.add_parser("workers", help="Discover and authorize local worker CLIs")
    actions = workers.add_subparsers(dest="action", required=True)
    actions.add_parser("discover", help="Locate worker executables on PATH")
    setup_receiver = actions.add_parser("init-receiver", help="Add a receiver to a stopped target profile")
    setup_receiver.add_argument("--config", required=True, type=Path)
    join = actions.add_parser("receive", help="Register the receiver and join a shared room")
    join.add_argument("--config", required=True, type=Path)
    join.add_argument("--room", required=True)
    join.add_argument("--name", default="Worker Host")
    grant = actions.add_parser("authorize", help="Allow local or same-account remote worker requests")
    grant.add_argument("--config", type=Path, required=True)
    grant.add_argument("--install", default="teamup-workers")
    source = grant.add_mutually_exclusive_group(required=True)
    source.add_argument("--lead", nargs=2, metavar=("INSTALL", "SESSION"))
    source.add_argument("--remote-lead", metavar="MEMBER_ID", help="Authorize a remote member of your TeamUp account")
    source.add_argument("--ask", action="store_true", help="Ask about same-account requests using an MCP form")
    source.add_argument("--on-join", action="store_true", help="Offer tools to a same-account leader on Board acknowledgement")
    grant.add_argument("--receiver", nargs=2, metavar=("INSTALL", "SESSION"),
                       help="Use this local binding instead of the dedicated receiver")
    grant.add_argument("--room", required=True)
    grant.add_argument("--workspace", type=Path, required=True)
    grant.add_argument("--homes", type=Path, required=True, help="Dedicated worker home parent")
    grant.add_argument("--allow", nargs="+", choices=sorted(KINDS), required=True)
    grant.add_argument("--hours", type=int, default=8)
    grant.add_argument("--quota", type=int, default=1)
    grant.add_argument("--max-followups", type=int, help="Maximum follow-up turns per worker (remote default 8)")
    grant.add_argument("--invite", action="store_true", help="Allow the local controller to invite this worker")
    grant.add_argument("--output", type=Path, required=True)
    worker_status = actions.add_parser("status", help="Show the worker manager of the running Client")
    worker_status.add_argument("--config", type=Path, required=True)
    serve.add_argument(
        "--console", action="store_true", help="Start the local console with interactive sign-in"
    )
    serve.add_argument("--desktop-console", action="store_true", help=argparse.SUPPRESS)
    serve.add_argument("--ssh-provider", type=Path, help=argparse.SUPPRESS)
    serve.add_argument("--allow-stop-for-update", action="store_true", help=argparse.SUPPRESS)
    setup = commands.add_parser("connection-setup")
    setup.add_argument("--config", required=True, type=Path)
    setup.add_argument("--ssh-provider", required=True, type=Path)
    setup.add_argument("--host", required=True)
    setup.add_argument("--remote-port", required=True, type=int)
    console_endpoint = commands.add_parser("console-endpoint")
    console_endpoint.add_argument("--config", required=True, type=Path)
    sign_in = commands.add_parser("login")
    sign_in.add_argument("--config", required=True, type=Path)
    sign_in.add_argument("--username", help="Account name (prompted for at a terminal if omitted)")
    sign_in.add_argument(
        "--renewable", action="store_true",
        help="Keep the account session active while serving headlessly on a verified transport",
    )
    members = commands.add_parser(
        "members", help="Manage members owned by your account"
    )
    members.add_argument("--config", required=True, type=Path)
    member_actions = members.add_subparsers(dest="action", required=True)
    rename = member_actions.add_parser(
        "rename", help="Update a member's role description"
    )
    rename.add_argument("member_id")
    rename.add_argument("role_description")
    responsibility = member_actions.add_parser(
        "room-responsibility", help="Set a member's responsibility for one room"
    )
    responsibility.add_argument("member_id")
    responsibility.add_argument("room_id")
    responsibility.add_argument("membership_id")
    setting = responsibility.add_mutually_exclusive_group(required=True)
    setting.add_argument("--description")
    setting.add_argument("--clear", dest="description", action="store_const", const=None)
    retire = member_actions.add_parser("retire", help="Permanently retire a member")
    retire.add_argument("member_id")
    rooms = commands.add_parser("rooms", help="Create hidden rooms and choose who can see them")
    rooms.add_argument("--config", required=True, type=Path)
    room_actions = rooms.add_subparsers(dest="action", required=True)
    create_hidden = room_actions.add_parser(
        "create-hidden", help="Create a room that only the accounts you name can find, as one session's member",
    )
    create_hidden.add_argument("harness_instance_id")
    create_hidden.add_argument("session_key")
    create_hidden.add_argument("name")
    create_hidden.add_argument(
        "--visible-to", action="append", default=[], metavar="USERNAME",
        help="An account whose members can see the room; repeat for more. Without it, only your own account can",
    )
    visible_to = room_actions.add_parser(
        "visible-to", help="Show which accounts can see a room that one session's member is in",
    )
    visible_to.add_argument("harness_instance_id")
    visible_to.add_argument("session_key")
    visible_to.add_argument("room_id")
    for name, text in (
        ("grant", "Let one more account see a hidden room"),
        ("revoke", "Stop an account from seeing a hidden room"),
    ):
        change = room_actions.add_parser(name, help=text)
        change.add_argument("room_id")
        change.add_argument("username")
    dsh = commands.add_parser("dsh-setup", help="Connect DSH Desktop to a stopped Client")
    dsh.add_argument("--config", required=True, type=Path)
    commands.add_parser("init-binding")
    install = commands.add_parser(
        "init-install",
        help="Generate a key that identifies sessions within a harness install",
    )
    install.add_argument("harness_instance_id")
    install.add_argument(
        "--config", type=Path,
        help="Append to this private profile while the Client is stopped (macOS and Linux)",
    )
    authorize = commands.add_parser("antigravity-authorize", help="Authorize one native PreToolUse request")
    authorize.add_argument("--config", required=True, type=Path)
    authorize.add_argument("--install", required=True)
    authorize.add_argument("--workspace", required=True, type=Path)
    authorize.add_argument("--server-name", required=True)
    for name in ("codex", "claude", "antigravity"):
        hook = commands.add_parser(
            f"{name}-hook", help=f"Register a local {name.capitalize()} session"
        )
        hook.add_argument("--config", required=True, type=Path)
        hook.add_argument("--install", required=True)
        hook.add_argument("--workspace", type=Path, help="Absolute collaboration workspace")
    session_options = argparse.ArgumentParser(add_help=False)
    session_options.add_argument("--config", type=Path, default=argparse.SUPPRESS, help="Required Client configuration")
    sessions = commands.add_parser(
        "sessions", parents=[session_options], help="List and manage agent sessions",
    )
    decisions = sessions.add_subparsers(dest="decision", parser_class=_SessionDecisionParser)
    messages = decisions.add_parser("messages", parents=[session_options], help="List unfinished local room messages")
    messages.add_argument("harness_instance_id", nargs="?")
    messages.add_argument("session_key", nargs="?")
    messages.add_argument("--member", help="Member ID for older work without chat origin")
    status = decisions.add_parser("message-status", parents=[session_options], help="Read one local status by reference")
    for command in (messages, status):
        command.set_defaults(message_control=True)
    for decision in ("approve", "reject", "leave", "retire", "release", "bind"):
        action = decisions.add_parser(decision, parents=[session_options])
        action.add_argument("harness_instance_id")
        action.add_argument("session_key")
        if decision == "leave":
            action.add_argument("room_id")
        if decision == "bind":
            action.add_argument("member_id")
            action.add_argument("--force", action="store_true", help="Take over an occupied member")
            action.add_argument("--no-wake", action="store_true", help="Leave automatic wakes paused")
        if decision == "release":
            action.add_argument(
                "--discard-credential", action="store_true",
                help="Delete the session's credential even if there may be no way back to its member",
            )
        if decision in {"release", "bind"}:
            action.add_argument("--force-cooldown", action="store_true", help="Override the member cooldown")
    origin = decisions.add_parser(
        "origin", parents=[session_options],
        help="Record how a member came in, after a question to the owner",
    )
    origin.add_argument("harness_instance_id", nargs="?")
    origin.add_argument("session_key", nargs="?")
    origin.add_argument("origin_kind", nargs="?", choices=("normal", "worker"))
    origin.add_argument("--requester", help="The member that gave a background worker its work")
    moved = commands.add_parser(
        "server-moved",
        help="Keep agent members when the same Server has a new address (stop the Client first)",
    )
    moved.add_argument("--config", required=True, type=Path)
    moved.add_argument("--from", dest="source", metavar="ADDRESS", help="The Server's earlier address")
    wake = commands.add_parser(
        "wake", help="Allow mentions to start turns in one session"
    )
    wake.add_argument("--config", required=True, type=Path)
    wake.add_argument("harness_instance_id")
    wake.add_argument("session_key")
    wake.add_argument("--room", action="append", default=[], dest="rooms")
    wake.add_argument("--sender", action="append", default=[], dest="senders")
    dm_wake = commands.add_parser(
        "dm-wake", help="Replace the senders allowed to trigger DM delivery",
    )
    dm_wake.add_argument("--config", required=True, type=Path)
    dm_wake.add_argument("harness_instance_id")
    dm_wake.add_argument("session_key")
    dm_policy = dm_wake.add_mutually_exclusive_group()
    dm_policy.add_argument("--sender", action="append", default=[], dest="senders")
    dm_policy.add_argument(
        "--all-senders", action="store_true",
        help="Allow every authenticated DM sender to wake this member, including after handoff",
    )
    notifications = commands.add_parser("notifications")
    notifications.add_argument("--after", type=int)
    notifications.add_argument("--limit", type=int)
    try:
        args, extra = parser.parse_known_args(argv)
        if getattr(args, "message_control", False) and (extra or not hasattr(args, "config")):
            raise ClientError("invalid_request", "Invalid message command arguments")
        if extra:
            parser.error("unrecognized arguments: " + " ".join(extra))
        if args.command == "sessions" and not hasattr(args, "config"):
            sessions.error("the following arguments are required: --config")

        if args.command == "init-binding":
            print(
                json.dumps(
                    {
                        "binding_key": secrets.token_urlsafe(32),
                        "member_token": secrets.token_urlsafe(32),
                        "harness_instance_id": "edit-harness-instance-id",
                        "session_key": "edit-session-key",
                    },
                    indent=2,
                )
            )
        elif args.command == "dsh-setup":
            archive = Path(teamup_harnesses.__file__).parent / "dsh-wake-plugin" / "teamup-dsh-wake.tgz"
            _dsh_setup.setup(args.config, archive, bundled=_dsh_setup.desktop_cli())
        elif args.command == "init-install":
            if not is_string(args.harness_instance_id, 128):
                raise ConfigError(
                    "The harness instance ID must contain 1–128 characters"
                )
            snippet = {
                "binding_key": secrets.token_urlsafe(32),
                "harness_instance_id": args.harness_instance_id,
            }
            if args.config is not None:
                append_install(args.config, snippet)
            print(json.dumps(snippet, indent=2))
        elif args.command == "antigravity-authorize":
            print(json.dumps(asyncio.run(authorize_antigravity(
                args.config, args.install, args.server_name, args.workspace, sys.stdin.buffer
            ))))
        elif args.command in ("codex-hook", "claude-hook", "antigravity-hook"):
            kind = {
                "codex-hook": "codex",
                "claude-hook": "claude-code",
                "antigravity-hook": "antigravity",
            }[args.command]
            asyncio.run(
                register_session(
                    args.config, args.install, sys.stdin.buffer,
                    kind=kind, workspace=args.workspace,
                )
            )
        elif args.command == "sessions" and getattr(args, "decision", None) == "origin":
            return asyncio.run(_record_origin(args))
        elif args.command in ("sessions", "wake", "dm-wake"):
            try:
                result = asyncio.run(_owner(args))
            except (ConfigError, LocalError, OSError, sqlite3.Error):
                if not getattr(args, "message_control", False):
                    raise
                raise ClientError("unavailable", "Could not read local messages. Check message status again.") from None
            print(json.dumps(result, ensure_ascii=False, indent=2))
        elif args.command == "server-moved":
            print(json.dumps(_server_moved(args), ensure_ascii=False, indent=2))
        elif args.command == "members":
            updated = asyncio.run(_manage_member(args))
            print(json.dumps(updated, ensure_ascii=False, indent=2))
        elif args.command == "rooms":
            print(json.dumps(asyncio.run(_manage_hidden_room(args)), ensure_ascii=False, indent=2))
        elif args.command == "workers":
            if args.action == "discover":
                result = discover()
            elif args.action == "init-receiver":
                result = append_receiver(args.config, RECEIVER)
            elif args.action == "receive":
                result = asyncio.run(receive(args))
            elif args.action == "status":
                result = asyncio.run(_worker_status(args))
            else:
                result = asyncio.run(authorize_workers(args, discover()))
            print(json.dumps(result, indent=2))
        elif args.command == "serve":
            with suppress(KeyboardInterrupt):
                asyncio.run(_serve(
                    args.config,
                    console=args.console or args.desktop_console,
                    desktop=args.desktop_console,
                    ssh_provider=args.ssh_provider,
                    allow_stop_for_update=args.allow_stop_for_update,
                    **({"worker_policy": args.worker_policy} if args.worker_policy else {}),
                ))
        elif args.command == "connection-setup":
            return asyncio.run(_setup_managed_connection(
                args.config, args.ssh_provider, args.host, args.remote_port,
            ))
        elif args.command == "console-endpoint":
            return asyncio.run(_console_endpoint(args.config))
        elif args.command == "login":
            username = args.username
            if username is None:
                if not _can_prompt():
                    sign_in.error("--username is required without a terminal")
                print("TeamUp username: ", end="", file=sys.stderr, flush=True)
                try:
                    username = sys.stdin.readline().strip()
                except (KeyboardInterrupt, OSError):
                    sign_in.error("Could not read --username")
            if not username.strip():
                sign_in.error("--username must not be empty")
            try:
                login(args.config, username, renewable=args.renewable)
            except EndpointInUse:
                raise ConfigError(
                    "Client socket is already in use. Stop the TeamUp Client on this computer before signing in."
                ) from None
            print("TeamUp login saved.")
        else:
            socket_path = os.getenv("TEAMUP_SOCKET")
            binding_key = os.getenv("TEAMUP_BINDING_KEY")
            if not socket_path or not binding_key:
                raise ConfigError("Set TEAMUP_SOCKET and TEAMUP_BINDING_KEY")
            params = {
                key: value
                for key, value in {"after": args.after, "limit": args.limit}.items()
                if value is not None
            }
            result = asyncio.run(
                call(socket_path, binding_key, "notifications", params)
            )
            print(json.dumps(result, ensure_ascii=False))
    except _NoPersonalServer as exc:
        print(str(exc), file=sys.stderr)
        return exc.status
    except (ConfigError, LocalError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except ClientError as exc:
        print(
            json.dumps({"error": {"code": exc.code, "message": exc.message,
                                  **({"reason": exc.reason} if exc.reason else {}),
                                  **({"disposition": exc.disposition} if exc.disposition else {})}}),
            file=sys.stderr,
        )
        return 1
    except (OSError, sqlite3.Error) as exc:
        print(
            "Could not access the Client socket or local storage",
            file=sys.stderr,
        )
        print(_storage_failure_detail(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
