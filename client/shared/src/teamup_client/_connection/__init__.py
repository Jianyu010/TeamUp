"""Durable connection intent and private transport lease for one Client profile."""

import asyncio
import os
import re
import sys
from collections.abc import Awaitable
from contextlib import AbstractAsyncContextManager, asynccontextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Protocol

from .._local import LocalError, private_file, require_socket_path

SSH_HOST = re.compile(r"(?:[a-zA-Z0-9_][a-zA-Z0-9_.-]*@)?[a-zA-Z0-9_][a-zA-Z0-9_.-]*")
ERRORS = frozenset({
    "host_verification_failed", "authentication_failed", "ssh_unavailable",
    "server_unavailable", "socket_conflict", "transport_unavailable",
})
INTENTS = {"connected", "disconnected"}


@dataclass(frozen=True)
class SSHSettings:
    host: str
    remote_port: int
    ssh_port: int | None = None
    identity_file: str | None = None

    @classmethod
    def parse(cls, value):
        if not (
            isinstance(value, dict)
            and {"host", "remote_port"} <= set(value) <= {"host", "remote_port", "ssh_port", "identity_file"}
            and isinstance(value["host"], str)
            and len(value["host"]) <= 255
            and SSH_HOST.fullmatch(value["host"])
            and type(value["remote_port"]) is int
            and 1 <= value["remote_port"] <= 65535
        ):
            raise ValueError("Enter a valid SSH host or alias and Server port.")
        port, key = value.get("ssh_port"), value.get("identity_file")
        if port is not None and (type(port) is not int or not 1 <= port <= 65535):
            raise ValueError("Invalid SSH port.")
        if key is not None and (not isinstance(key, str) or not Path(key).is_absolute()
                                or any(ord(c) < 32 or c in "%$" for c in key)):
            raise ValueError("Use an absolute SSH identity file path.")
        return cls(value["host"], value["remote_port"], port, key)


class TransportError(OSError):
    def __init__(self, code, *, permanent=False):
        self.code = code if code in ERRORS else "transport_unavailable"
        # Another attempt cannot succeed while this Client runs.
        self.permanent = permanent
        super().__init__(self.code)


class Transport(Protocol):
    def open(self) -> AbstractAsyncContextManager[Awaitable[int]]: ...

    async def verify_stopped(self) -> None: ...


def _read_intent(path):
    try:
        with os.fdopen(private_file(path), "rb") as source:
            value = source.read(32)
    except FileNotFoundError:
        return "connected"
    for intent in INTENTS:
        if value == (intent + "\n").encode():
            return intent
    raise OSError("Could not read the saved TeamUp connection intent")


def _save_intent(path, intent):
    temporary = None
    try:
        with NamedTemporaryFile(mode="wb", dir=path.parent, delete=False) as target:
            temporary = Path(target.name)
            target.write((intent + "\n").encode())
            target.flush()
            os.fsync(target.fileno())
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


class Connection:
    """Reconcile one profile's saved intent while its Client holds the socket lock."""

    def __init__(self, path, transport: Transport, *, retry_delay=2):
        self._path = path
        self._transport = transport
        self._retry_delay = retry_delay
        self._lock = asyncio.Lock()
        self._intent = _read_intent(path)
        self._ready = False
        self._closing = False
        self._error: str | None = None
        self._runner: asyncio.Task | None = None

    async def __aenter__(self):
        if self._intent == "connected":
            self._runner = asyncio.create_task(self._supervise())
        return self

    async def __aexit__(self, *_args):
        await self._stop()

    def available(self):
        return not self._closing and self._intent == "connected" and self._ready

    def status(self):
        state = "disconnected"
        if self._intent == "connected":
            state = "ready" if self._ready else "connecting"
        result = {"intent": self._intent, "state": state}
        if self._intent == "connected" and self._error is not None:
            result["error"] = self._error
        return result

    async def set_intent(self, intent):
        if intent not in INTENTS:
            raise ValueError("Invalid connection intent")
        async with self._lock:
            if self._closing:
                raise OSError("The TeamUp Client is shutting down")
            if intent == "connected" and self._runner is not None and self._runner.cancelling():
                await self._stop()
            if intent != self._intent:
                _save_intent(self._path, intent)
                self._intent = intent
            if intent == "disconnected":
                await self._stop()
            elif self._runner is None:
                self._error = None
                self._runner = asyncio.create_task(self._supervise())
            return self.status()

    async def shutdown(self):
        """Release this process's transport without changing the saved intent."""
        async with self._lock:
            self._closing = True
            await self._stop()

    async def _stop(self):
        if self._runner is not None:
            if not self._runner.cancelling():
                self._runner.cancel()
            (outcome,) = await asyncio.shield(asyncio.gather(self._runner, return_exceptions=True))
            if isinstance(outcome, BaseException) and not isinstance(outcome, asyncio.CancelledError):
                raise outcome
            self._runner = None
        await self._transport.verify_stopped()

    async def _supervise(self):
        delay = self._retry_delay
        while True:
            try:
                async with self._transport.open() as exited:
                    self._ready = True
                    self._error = None
                    delay = self._retry_delay
                    await exited
                self._error = "transport_unavailable"
            except TransportError as error:
                task = asyncio.current_task()
                if task is not None and task.cancelling():
                    raise
                self._error = error.code
                if error.permanent:
                    return
            finally:
                self._ready = False
            await asyncio.sleep(delay)
            delay = min(30, delay * 2)


class SSHProvider:
    """Lease a dedicated forward through the packaged macOS transport adapter."""

    def __init__(self, program, socket, settings):
        self._program = program
        self._socket = socket
        self._settings = settings

    def _can_exist(self):
        try:
            require_socket_path(self._socket)
        except LocalError:
            return False
        return True

    def _command(self):
        return (
            sys.executable, "-I", str(self._program),
            "--socket", str(self._socket), "--host", self._settings.host,
            "--remote-port", str(self._settings.remote_port),
            *(("--ssh-port", str(self._settings.ssh_port)) if self._settings.ssh_port else ()),
            *(("--identity-file", self._settings.identity_file) if self._settings.identity_file else ()),
        )

    async def verify_stopped(self):
        if not self._can_exist():
            return  # No forward was ever started there.
        try:
            process = await asyncio.create_subprocess_exec(
                *self._command(), "--verify-stopped",
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
        except OSError:
            raise TransportError("transport_unavailable") from None
        try:
            async with asyncio.timeout(3):
                stopped = await process.wait() == 0
        except TimeoutError:
            with suppress(ProcessLookupError):
                process.kill()
            await process.wait()
            stopped = False
        if not stopped:
            raise TransportError("transport_unavailable")

    @asynccontextmanager
    async def open(self):
        if not self._can_exist():
            raise TransportError("transport_unavailable", permanent=True)
        try:
            process = await asyncio.create_subprocess_exec(
                *self._command(),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                limit=256,
            )
        except OSError:
            raise TransportError("transport_unavailable") from None
        assert process.stdout is not None
        ready = False
        try:
            try:
                async with asyncio.timeout(18):
                    response = (await process.stdout.readline()).decode("ascii").strip()
            except (TimeoutError, ValueError):
                raise TransportError("transport_unavailable") from None
            if response != "ready":
                raise TransportError(response)
            ready = True
            yield asyncio.create_task(process.wait())
        finally:
            stopped = await self._stop(process)
            if not stopped and (ready or process.returncode is None or process.returncode < 0):
                raise TransportError("transport_unavailable")

    @staticmethod
    async def _stop(process):
        assert process.stdin is not None
        process.stdin.close()
        try:
            async with asyncio.timeout(7):
                return await process.wait() == 0
        except TimeoutError:
            with suppress(ProcessLookupError):
                process.terminate()
        try:
            async with asyncio.timeout(4):
                return await process.wait() == 0
        except TimeoutError:
            with suppress(ProcessLookupError):
                process.kill()
            with suppress(TimeoutError):
                async with asyncio.timeout(2):
                    await process.wait()
            return False
