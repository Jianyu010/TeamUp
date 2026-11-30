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

from .._local import private_file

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

    @classmethod
    def parse(cls, value):
        if not (
            isinstance(value, dict)
            and set(value) == {"host", "remote_port"}
            and isinstance(value["host"], str)
            and len(value["host"]) <= 255
            and SSH_HOST.fullmatch(value["host"])
            and type(value["remote_port"]) is int
            and 1 <= value["remote_port"] <= 65535
        ):
            raise ValueError("Enter a valid SSH host or alias and Server port.")
        return cls(value["host"], value["remote_port"])


class TransportError(Exception):
    def __init__(self, code):
        self.code = code if code in ERRORS else "transport_unavailable"
        super().__init__(self.code)


class Transport(Protocol):
    def open(self) -> AbstractAsyncContextManager[Awaitable[int]]: ...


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
        self._error: str | None = None
        self._runner: asyncio.Task | None = None

    async def __aenter__(self):
        if self._intent == "connected":
            self._runner = asyncio.create_task(self._supervise())
        return self

    async def __aexit__(self, *_args):
        await self._stop()

    def available(self):
        return self._intent == "connected" and self._ready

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

    async def _stop(self):
        if self._runner is None:
            return
        if not self._runner.cancelling():
            self._runner.cancel()
        await asyncio.shield(asyncio.gather(self._runner, return_exceptions=True))
        self._runner = None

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
                self._error = error.code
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

    @asynccontextmanager
    async def open(self):
        try:
            process = await asyncio.create_subprocess_exec(
                sys.executable, "-I", str(self._program),
                "--socket", str(self._socket), "--host", self._settings.host,
                "--remote-port", str(self._settings.remote_port),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                limit=256,
            )
        except OSError:
            raise TransportError("transport_unavailable") from None
        assert process.stdout is not None
        try:
            try:
                async with asyncio.timeout(18):
                    response = (await process.stdout.readline()).decode("ascii").strip()
            except (TimeoutError, ValueError):
                raise TransportError("transport_unavailable") from None
            if response != "ready":
                raise TransportError(response)
            yield asyncio.create_task(process.wait())
        finally:
            await self._stop(process)

    @staticmethod
    async def _stop(process):
        assert process.stdin is not None
        process.stdin.close()
        try:
            async with asyncio.timeout(7):
                await process.wait()
        except TimeoutError:
            with suppress(ProcessLookupError):
                process.terminate()
            await process.wait()
