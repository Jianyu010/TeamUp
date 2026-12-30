"""Codex queue transport and exact-input observation."""

import asyncio
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from uuid import UUID

from teamup_client.wake_driver import WakeObservation, is_uuid, wake_input_digest

CODEX_TIMEOUT = 15
CODEX_RPC_TIMEOUT = 5
# The ChatGPT desktop build; other installs may lack `queue --resume`.
BUNDLED_CODEX = Path(
    "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app"
    "/Contents/MacOS/codex"
)


def default_codex_command(platform=sys.platform):
    if platform == "darwin" and os.access(BUNDLED_CODEX, os.X_OK):
        return (str(BUNDLED_CODEX),)
    return ()


def default_codex_queue_tracking(codex_command, configured=None):
    if configured is not None:
        return bool(configured)
    if not codex_command:
        return False
    return Path(codex_command[0]).name.lower() in {"codex", "codex.exe"}


class _UnsupportedCodexRpc(Exception):
    """The configured executable explicitly rejected the experimental interface."""


class _CodexRpcError(Exception):
    def __init__(self, code, message):
        self.code = code
        super().__init__(message)


async def _reap_codex(process):
    if process.returncode is None:
        with suppress(ProcessLookupError):
            process.kill()
    await process.wait()


def _codex_environment(home):
    return {**os.environ, "CODEX_HOME": os.fspath(home)} if home is not None else None


async def _codex_help(command, subcommand, *, home=None):
    process = await asyncio.create_subprocess_exec(
        *command,
        subcommand,
        "--help",
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        env=_codex_environment(home),
    )
    try:
        async with asyncio.timeout(CODEX_RPC_TIMEOUT):
            output, _ = await process.communicate()
            return process.returncode, output.decode("utf-8", "replace")
    finally:
        await _reap_codex(process)


@asynccontextmanager
async def _codex_rpc(command, *, home=None):
    """Use a short-lived stdio observer and bound the entire probe, including pagination."""
    extra = (
        {"creationflags": subprocess.CREATE_NO_WINDOW}
        if sys.platform == "win32"
        else {}
    )
    process = await asyncio.create_subprocess_exec(
        *command,
        "app-server",
        "--disable",
        "daemon_auto_start",
        "--listen",
        "stdio://",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env=_codex_environment(home),
        # Full turn items may include tool output much larger than asyncio's 64 KiB default.
        limit=16 * 1024 * 1024,
        **extra,
    )
    request_id = 0
    writer, reader = process.stdin, process.stdout
    assert writer is not None and reader is not None

    async def request(method, params):
        nonlocal request_id
        request_id += 1
        payload = {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": method,
            "params": params,
        }
        writer.write((json.dumps(payload, ensure_ascii=False) + "\n").encode())
        await writer.drain()
        while raw := await reader.readline():
            response = json.loads(raw)
            if not isinstance(response, dict):
                raise TypeError("Invalid Codex RPC response")
            if response.get("id") != request_id or "method" in response:
                continue
            error = response.get("error")
            if isinstance(error, dict):
                code = error.get("code")
                message = str(error.get("message", ""))
                detail = message.casefold()
                if code == -32601 or (
                    code in (-32600, -32602)
                    and ("experimentalapi" in detail or "unknown method" in detail)
                ):
                    raise _UnsupportedCodexRpc
                raise _CodexRpcError(code, message)
            result = response.get("result")
            if not isinstance(result, dict):
                raise TypeError("Malformed Codex RPC result")
            return result
        raise OSError("Codex app-server closed stdout")

    try:
        async with asyncio.timeout(CODEX_RPC_TIMEOUT):
            try:
                await request(
                    "initialize",
                    {
                        "clientInfo": {"name": "teamup-client", "version": "1.0"},
                        "capabilities": {"experimentalApi": True},
                    },
                )
            except OSError:
                # Distinguish a CLI without stdio RPC from a temporary observer failure.
                code, help_text = await _codex_help(command, "app-server", home=home)
                if (code == 0 and "--listen" not in help_text) or (
                    code == 2 and "unrecognized subcommand" in help_text.casefold()
                ):
                    raise _UnsupportedCodexRpc from None
                raise
            writer.write(b'{"jsonrpc":"2.0","method":"initialized","params":{}}\n')
            await writer.drain()
            yield request
    finally:
        writer.close()
        await _reap_codex(process)


def _page_items(page):
    items = page.get("data")
    if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
        raise ValueError("Malformed Codex RPC page")
    return items


async def _codex_items(request, method, thread, **params):
    query = {"threadId": thread, **params}
    seen_cursors: set[str] = set()
    while True:
        page = await request(method, query)
        for item in _page_items(page):
            yield item
        cursor = page.get("nextCursor")
        if cursor is None:
            return
        if not isinstance(cursor, str) or not cursor or cursor in seen_cursors:
            raise ValueError("Malformed Codex pagination cursor")
        seen_cursors.add(cursor)
        query = {**query, "cursor": cursor}


async def _codex_queue_item(request, address, client_id, submission_id):
    async for item in _codex_items(request, "thread/queue/list", address, limit=32):
        item_id = item.get("id")
        if item.get("clientUserMessageId") != client_id:
            if submission_id and item_id == submission_id:
                raise ValueError("Codex queue item has a different client message ID")
            continue
        if (
            not isinstance(item_id, str)
            or not item_id
            or (submission_id and item_id != submission_id)
        ):
            raise ValueError("Codex queue item has a different submission ID")
        return item
    return None


def _codex_plain_text(content):
    if isinstance(content, list) and len(content) == 1:
        part = content[0]
        if (
            isinstance(part, dict)
            and part.get("type") == "text"
            and isinstance(part.get("text"), str)
            and part.get("text_elements", []) == []
        ):
            return part["text"]


def _codex_batch_text(content):
    text = _codex_plain_text(content)
    if text is None:
        raise ValueError("Expected a single plain text Codex batch input")
    return text


def _cli_user_message_id(client_id):
    # The queue CLI can let Codex assign the ID instead of supplying a TeamUp marker.
    return client_id is None or (is_uuid(client_id) and UUID(client_id).version == 7)


class CodexDriver:
    """Codex always queues. Delivery owns its durable, single outstanding slot."""

    delivery_mode = "queue"
    max_in_flight = 1

    def __init__(self, command, *, queue_tracking=False, homes=()):
        self._command = tuple(command)
        self._homes = tuple(Path(home) for home in homes)
        self._thread_homes: dict[str, Path] = {}
        self.queue_tracking = bool(queue_tracking)
        self._rpc_homes = set(self._homes or (None,)) if self.queue_tracking else set()
        self._update_homes = self._rpc_homes.copy()
        self._unobservable_homes: set[Path | None] = set()
        self._cli_resume: dict[Path | None, bool] = {}

    async def _thread_in_home(self, address, home):
        if not home.is_dir():
            return None
        try:
            async with _codex_rpc(self._command, home=home) as request:
                receipt = await request("thread/read", {"threadId": address})
                thread = receipt.get("thread")
                if isinstance(thread, dict) and thread.get("id") == address:
                    return True
        except _CodexRpcError as exc:
            detail = str(exc).casefold()
            if address in detail and (
                detail.startswith("thread not loaded:") or "no rollout found for thread" in detail
            ):
                return False
        except (_UnsupportedCodexRpc, OSError, TypeError, ValueError, RecursionError):
            pass
        return None

    async def _home_for(self, address):
        if not self._homes:
            return None
        key = address.lower()
        home = self._thread_homes.get(key)
        if home is None:
            matches = await asyncio.gather(
                *(self._thread_in_home(key, home) for home in self._homes)
            )
            if None in matches or matches.count(True) != 1:
                raise OSError("Could not verify a unique Codex home for the thread")
            home = self._homes[matches.index(True)]
            home = self._thread_homes.setdefault(key, home)
        return home

    @property
    def batch_tracking_available(self):
        return bool(self._command) and bool(self._rpc_homes)

    @property
    def batch_updates_available(self):
        return self.batch_tracking_available and bool(self._rpc_homes & self._update_homes)

    async def __call__(self, address, token, text, *, permitted=None):
        if not self._command or not is_uuid(address):
            return False
        try:
            return await self._queue_cli(address, text, permitted=permitted)
        except (OSError, ValueError):
            return False

    async def _queue_cli(self, address, text, *, resume=True, permitted=None):
        home = await self._home_for(address)
        if resume and home not in self._cli_resume:
            code, help_text = await _codex_help(self._command, "queue", home=home)
            self._cli_resume[home] = code == 0 and bool(
                re.search(r"(?<![\w-])--resume(?![\w-])", help_text)
            )
        if permitted is not None and not permitted():
            raise PermissionError("Wake submission permission changed")
        return await submit_codex(
            self._command,
            address,
            None,
            text,
            resume=resume and self._cli_resume[home],
            home=home,
        )

    async def submit_notice(self, address, token, text):
        if not self._command or not is_uuid(address):
            return False
        try:
            return await self._queue_cli(address, text, resume=False)
        except (OSError, ValueError):
            return False

    async def _submit_rpc(self, address, marker, text, *, batch, permitted=None):
        if not self.batch_tracking_available:
            return {"status": "unsupported"}
        client_id = f"teamup-wake-{marker}"
        writing = False
        checking_turns = False
        home = None
        try:
            home = await self._home_for(address)
            if home not in self._rpc_homes:
                return {"status": "unsupported"}
            async with _codex_rpc(self._command, home=home) as request:
                queue = _codex_items(request, "thread/queue/list", address, limit=1)
                if await anext(queue, None) is not None:
                    return {"status": "busy"}
                if not batch:
                    checking_turns = True
                    turns = await request(
                        "thread/turns/list", {"threadId": address, "limit": 1}
                    )
                    checking_turns = False
                    if any(t.get("status") == "inProgress" for t in _page_items(turns)):
                        return {"status": "busy"}
                if permitted is not None and not permitted():
                    return {"status": "busy"}
                writing = True
                receipt = await request(
                    "thread/queue/add",
                    {
                        "threadId": address,
                        "clientUserMessageId": client_id,
                        "input": [{"type": "text", "text": text}],
                    },
                )
                submission = receipt.get("queuedSubmission")
                if (
                    not isinstance(submission, dict)
                    or submission.get("clientUserMessageId") != client_id
                    or (batch and _codex_batch_text(submission.get("input")) != text)
                ):
                    return {"status": "unknown"}
                submission_id = submission.get("id")
                if not isinstance(submission_id, str) or not submission_id:
                    return {"status": "unknown"}
                return {"status": "in_flight", "submission_id": submission_id}
        except _UnsupportedCodexRpc:
            # Explicit method rejection cannot have enqueued this call.
            if not checking_turns:
                self._rpc_homes.discard(home)
            return {"status": "unsupported"}
        except _CodexRpcError as error:
            if error.code == -32602 or "no rollout found" in str(error).lower():
                return {"status": "failed"}
        except (OSError, ValueError, TypeError, RecursionError):
            pass
        return {"status": "unknown" if writing else "busy"}

    async def submit_batch(
        self, address, marker, text, *, permitted: Callable[[], bool] | None = None
    ):
        """Queue tracked input even during an unrelated turn."""
        if not self._command or not is_uuid(address):
            return {"status": "failed"}
        return await self._submit_rpc(
            address, marker, text, batch=True, permitted=permitted
        )

    async def update_batch(
        self, address, marker, submission_id, text, *, permitted: Callable[[], bool] | None = None
    ):
        """Replace the exact queued submission and verify the returned input."""
        if not self.batch_updates_available:
            return "unsupported"
        if (
            not is_uuid(address)
            or not isinstance(submission_id, str)
            or not submission_id
        ):
            return "ambiguous"
        client_id = f"teamup-wake-{marker}"
        writing = False
        home = None
        try:
            home = await self._home_for(address)
            if home not in self._rpc_homes or home not in self._update_homes:
                return "unsupported"
            async with _codex_rpc(self._command, home=home) as request:
                queued = await _codex_queue_item(
                    request, address, client_id, submission_id
                )
                if queued is None:
                    return "ambiguous"
                _codex_batch_text(queued.get("input"))
                if permitted is not None and not permitted():
                    return "blocked"
                writing = True
                receipt = await request(
                    "thread/queue/update",
                    {
                        "threadId": address,
                        "queuedSubmissionId": submission_id,
                        "input": [{"type": "text", "text": text}],
                    },
                )
                updated = receipt.get("queuedSubmission")
                if (
                    isinstance(updated, dict)
                    and updated.get("id") == submission_id
                    and updated.get("clientUserMessageId") == client_id
                    and _codex_batch_text(updated.get("input")) == text
                ):
                    return "updated"
        except _UnsupportedCodexRpc:
            if writing:
                self._update_homes.discard(home)
                return "unsupported"
        except (_CodexRpcError, OSError, ValueError, TypeError, RecursionError):
            pass
        return "ambiguous"

    async def submit_tracked(
        self, address, event_id, text, *,
        permitted=None, fallback_text=None, begin_fallback_write=None,
    ):
        if not self._command or not is_uuid(address):
            return {"status": "failed"}
        receipt = await self._submit_rpc(
            address, event_id, text, batch=False, permitted=permitted,
        )
        if receipt["status"] != "unsupported":
            return receipt

        # Catch-up summaries lack a per-event receipt in CLI-only mode.
        if str(event_id).startswith("catch-up-"):
            return {"status": "untracked_notice"}

        allow_cli_write = begin_fallback_write if begin_fallback_write is not None else permitted
        try:
            accepted = await self._queue_cli(
                address, fallback_text if fallback_text is not None else text,
                resume=not str(event_id).startswith("departure-"),
                permitted=allow_cli_write,
            )
        except FileNotFoundError:
            return {"status": "failed"}
        except OSError:
            return {"status": "busy"}  # Any failure here precedes CLI submission.
        if fallback_text is not None:
            if accepted is None:
                return {"status": "unknown_untracked"}
            return {"status": "submitted" if accepted else "failed"}
        if accepted is None:
            return {"status": "unknown"}
        return (
            {"status": "in_flight", "submission_id": None}
            if accepted
            else {"status": "failed"}
        )

    async def inspect_in_flight(
        self, address, event_id, submission_id, *, retract=False, control_digest=None,
    ):
        observation = await self._inspect_tracked(
            address, event_id, submission_id, retract=retract, batch=False,
            control_digest=control_digest,
        )
        return observation.status

    async def inspect_batch(self, address, marker, submission_id, *, retract=False):
        """Report queue identity and fingerprints of the correlated input."""
        return await self._inspect_tracked(
            address, marker, submission_id, retract=retract, batch=True
        )

    async def inspect_queue(self, address):
        """Read every page, including pages after the first item, without resuming."""
        if not self.queue_tracking or not self._command or not is_uuid(address):
            return "unknown"
        deadline = asyncio.get_running_loop().time() + CODEX_RPC_TIMEOUT
        count = 0
        try:
            async with asyncio.timeout_at(deadline):
                home = await self._home_for(address)
                async with _codex_rpc(self._command, home=home) as request:
                    async for item in _codex_items(request, "thread/queue/list", address, limit=32):
                        count += 1
                        if count >= 1024 or not isinstance(item.get("id"), str) or not item["id"]:
                            return "unknown"
        except (_UnsupportedCodexRpc, _CodexRpcError, OSError, ValueError, TypeError, RuntimeError, AttributeError):
            return "unknown"
        if asyncio.get_running_loop().time() >= deadline:
            return "unknown"
        return "pending" if count else "empty"

    async def inspect_turn(self, address, marker, submission_id):
        """Inspect full turns for release. Only the client ID survives queue consumption."""
        if not self.queue_tracking or not self._command or not is_uuid(address) or not marker:
            return "unknown"
        loop = asyncio.get_running_loop()
        # Leave room for observer shutdown before the Client's five-second limit.
        deadline = loop.time() + CODEX_RPC_TIMEOUT * 0.99
        budget = asyncio.timeout_at(deadline)
        client_id = f"teamup-wake-{marker}"
        seen: set[str] = set()
        remaining = 1024
        previous_start = None
        reading_history = False
        try:
            async with budget:
                home = await self._home_for(address)
                async with _codex_rpc(self._command, home=home) as request:
                    query = {"threadId": address, "sortDirection": "desc", "itemsView": "full"}
                    while remaining:
                        reading_history = bool(seen)
                        page = await request("thread/turns/list", {**query, "limit": min(8, remaining)})
                        reading_history = False
                        if loop.time() >= deadline:
                            return "not_found" if seen else "unknown"
                        turns = _page_items(page)
                        cursor = page.get("nextCursor")
                        if cursor is not None and (
                            not turns or not isinstance(cursor, str) or not cursor or cursor in seen
                        ):
                            return "unknown"
                        if len(turns) > remaining:
                            return "unknown"
                        if any(turn.get("status") == "inProgress" for turn in turns):
                            return "active"
                        match = None
                        dated = 0
                        for turn in turns:
                            # Codex timestamps have second precision. Compare known
                            # starts across nulls and page boundaries, allowing ties.
                            start = turn.get("startedAt")
                            if type(start) is int:
                                if previous_start is not None and start > previous_start:
                                    return "unknown"
                                previous_start = start
                                dated += 1
                            status = turn.get("status")
                            if status not in ("completed", "failed", "interrupted"):
                                return "unknown"
                            items = turn.get("items")
                            if turn.get("itemsView") != "full" or not isinstance(items, list):
                                return "unknown"
                            for item in items:
                                if not isinstance(item, dict) or not isinstance(item.get("type"), str):
                                    return "unknown"
                                if item["type"] == "userMessage":
                                    identifier = item.get("clientId")
                                    if identifier is not None and not isinstance(identifier, str):
                                        return "unknown"
                                    if identifier == client_id and match is None:
                                        match = "interrupted" if status == "interrupted" else "ended"
                        if not seen and cursor is not None and dated < 2:
                            return "unknown"
                        remaining -= len(turns)
                        if loop.time() >= deadline:
                            return "not_found" if seen else "unknown"
                        if match or cursor is None or not remaining:
                            return match or "not_found"
                        # A complete newest page rules out visible activity in this
                        # session. Only the history search may time out from here.
                        seen.add(cursor)
                        query["cursor"] = cursor
        except TimeoutError:
            return "not_found" if reading_history and budget.expired() else "unknown"
        except (_UnsupportedCodexRpc, _CodexRpcError, OSError, ValueError, TypeError,
                RuntimeError, AttributeError):
            return "unknown"
        return "unknown"

    async def untracked_queue_empty(self, address):
        """Check a handled slot without a receipt independently of turn history."""
        if not self._homes or not self.queue_tracking or not is_uuid(address):
            return False
        try:
            home = await self._home_for(address)
            async with _codex_rpc(self._command, home=home) as request:
                queue = _codex_items(request, "thread/queue/list", address, limit=1)
                return await anext(queue, None) is None
        except (_UnsupportedCodexRpc, _CodexRpcError, OSError, ValueError, TypeError, RecursionError):
            return False

    async def _inspect_tracked(
        self, address, marker, submission_id, *, retract, batch, control_digest=None,
    ):
        unsupported = WakeObservation("ambiguous" if retract else "unsupported")
        if not self.queue_tracking:
            return unsupported
        if not is_uuid(address):
            return WakeObservation("ambiguous")
        client_id = f"teamup-wake-{marker}"
        home = None
        queue_read = False
        try:
            home = await self._home_for(address)
            if home in self._unobservable_homes:
                return unsupported
            async with _codex_rpc(self._command, home=home) as request:
                queued = await _codex_queue_item(
                    request, address, client_id, submission_id
                )
                queue_read = True
                if queued is not None:
                    digest = None
                    if batch or control_digest is not None:
                        text = _codex_batch_text(queued.get("input"))
                        digest = wake_input_digest(text)
                    queued_id = queued["id"]
                    if not retract:
                        if control_digest is not None and control_digest != digest:
                            return WakeObservation("ambiguous")
                        return WakeObservation("queued", digest, queued_id)
                    receipt = await request(
                        "thread/queue/delete",
                        {
                            "threadId": address,
                            "queuedSubmissionId": queued_id,
                        },
                    )
                    if receipt.get("deleted") is True:
                        return WakeObservation("retracted", digest, queued_id)
                    # Queue consumption may have raced the delete. Inspect its turn.
                newer_completion = None
                async for turn in _codex_items(
                    request, "thread/turns/list", address, limit=8, itemsView="full"
                ):
                    items = turn.get("items")
                    if not isinstance(items, list):
                        continue
                    user_items = [
                        item
                        for item in items
                        if isinstance(item, dict) and item.get("type") == "userMessage"
                    ]
                    matches = [item for item in user_items if item.get("clientId") == client_id]
                    if not matches and control_digest is not None and submission_id is None:
                        matches = [
                            item for item in user_items
                            if _cli_user_message_id(item.get("clientId"))
                            and (text := _codex_plain_text(item.get("content"))) is not None
                            and wake_input_digest(text) == control_digest
                        ]
                        if matches:
                            queue = _codex_items(request, "thread/queue/list", address, limit=1)
                            if await anext(queue, None) is not None:
                                return WakeObservation("ambiguous")
                    turn_id = turn.get("id")
                    if not matches:
                        if turn.get("status") == "completed" and isinstance(turn_id, str) and turn_id:
                            newer_completion = turn_id
                        continue
                    # Other app-servers can see an active Desktop turn as interrupted.
                    # Only a later completed turn rules out that case.
                    if (
                        turn.get("status") == "interrupted" and not retract and not batch
                        and marker.startswith("control-") and submission_id and control_digest
                        and newer_completion and isinstance(turn_id, str) and turn_id
                        and turn_id != newer_completion and len(matches) == 1
                    ):
                        text = _codex_plain_text(matches[0].get("content"))
                        if text is not None and wake_input_digest(text) == control_digest:
                            queue = _codex_items(request, "thread/queue/list", address, limit=1)
                            if await anext(queue, None) is None:
                                return WakeObservation("interrupted_control")
                        return WakeObservation("ambiguous")
                    status = {
                        "completed": "completed",
                        "failed": "failed_turn",
                        "inProgress": "in_progress",
                    }.get(turn.get("status"), "ambiguous")
                    if status == "ambiguous" or (not batch and control_digest is None):
                        return WakeObservation(status)
                    if len(matches) != 1:
                        return WakeObservation("ambiguous")
                    text = _codex_batch_text(matches[0].get("content"))
                    digest = wake_input_digest(text)
                    without_final_lf = None
                    if (batch or marker.startswith("dm-")) and status == "completed" and text.endswith("\n"):
                        without_final_lf = wake_input_digest(text[:-1])
                    if control_digest is not None and control_digest not in (digest, without_final_lf):
                        return WakeObservation("ambiguous")
                    return WakeObservation(status, digest, digest_without_final_lf=without_final_lf)
                if self._homes and not batch and submission_id is None:
                    queue = _codex_items(request, "thread/queue/list", address, limit=1)
                    if await anext(queue, None) is None:
                        return WakeObservation("untracked_empty")
        except _UnsupportedCodexRpc:
            if not queue_read:
                self._unobservable_homes.add(home)
                return unsupported
        except (_CodexRpcError, OSError, ValueError, TypeError, RecursionError):
            pass
        return WakeObservation("ambiguous")


async def submit_codex(command, address, token, text, *, resume=True, home=None):
    """Queue one user message on a Codex thread through the Codex CLI.

    Returns True when the CLI queued it, False when it did not, and None when
    it timed out and the result is unknown.
    """
    if not command or not is_uuid(address):
        return False
    try:
        process = await asyncio.create_subprocess_exec(
            *command,
            "queue",
            "--disable",
            "daemon_auto_start",
            *(("--resume",) if resume else ()),
            "--thread",
            address,
            "--message",
            text,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            env=_codex_environment(home),
        )
    except (OSError, ValueError):
        return False
    try:
        async with asyncio.timeout(CODEX_TIMEOUT):
            exit_code = await process.wait()
            return None if exit_code < 0 else exit_code == 0
    except TimeoutError:
        return None
    finally:
        # Also on cancellation: never leave a CLI that may still queue the text.
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
            await process.wait()
