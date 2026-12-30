"""One native turn in a new or explicitly identified local worker conversation."""

import asyncio
import json
import os
import re
import shutil
import signal
from contextlib import closing, suppress
from pathlib import Path

_OUTPUT_LIMIT = 8 * 1024 * 1024
_DRAIN_SECONDS = 0.5
_SETTINGS = {
    "codex": ("CODEX_HOME", ".codex", "CODEX_API_KEY", "OPENAI_BASE_URL"),
    "claude-code": ("CLAUDE_CONFIG_DIR", ".claude", "ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL"),
    "dsh": ("DSH_HOME", ".dsh", "DEEPSEEK_API_KEY", "DEEPSEEK_BASE_URL"),
}


def discover():
    """Report local executables without running them or reading account state."""
    return {kind: shutil.which("claude" if kind == "claude-code" else kind) for kind in _SETTINGS}


def _command(kind, executable, session):
    if session is not None and not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}", session):
        raise ValueError("Invalid worker session")
    if kind == "codex":
        return [executable, "exec", *(["resume"] if session else []), "--json",
                *([session] if session else []), "-"]
    if kind == "claude-code":
        return [executable, "-p", "--output-format", "json", "--strict-mcp-config",
                "--disable-slash-commands", "--setting-sources", "user",
                *(["--resume", session] if session else [])]
    if kind == "dsh":
        return [executable, "--profile", "headless", "--json",
                *(["--session-id", session] if session else []), "-"]
    raise ValueError("Unsupported worker harness")


def _environment(kind, executable, home):
    directory, subdir, *keys = _SETTINGS[kind]
    env = {
        "HOME": str(home),
        directory: str(home / subdir),
        "PATH": os.pathsep.join((str(executable.parent), os.defpath, "/usr/local/bin", "/opt/homebrew/bin")),
        "LANG": "en_US.UTF-8",
        "NO_PROXY": "127.0.0.1,localhost,::1",
        "no_proxy": "127.0.0.1,localhost,::1",
        **{key: os.environ[key] for key in keys if key in os.environ},
    }
    if kind == "claude-code":
        env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] = "1"
    return env


def _decode(kind, output, session):
    identity = answer = None
    complete = False
    for line in output.splitlines():
        if not line.strip():
            continue
        event = json.loads(line)
        tag = event["type"]
        if tag in ("error", "turn.failed") or event.get("is_error"):
            raise ValueError("Worker turn failed")
        if identity is not None and tag in {"session", "thread.started", "result"}:
            raise ValueError("Ambiguous worker identity")
        if kind == "claude-code" and tag == "result" and event["subtype"] == "success":
            identity, answer, complete = event["session_id"], event["result"], True
        elif kind == "dsh":
            if tag == "session":
                identity = event["sessionId"]
            elif tag == "final":
                answer, complete = event["text"], True
        elif kind == "codex":
            if tag == "thread.started":
                identity = event["thread_id"]
            elif tag == "item.completed" and event["item"]["type"] == "agent_message":
                answer = event["item"]["text"]
            elif tag == "turn.completed":
                complete = True
        if identity is not None and session and identity != session:
            raise ValueError("Worker session changed")
    if not (
        complete and isinstance(identity, str)
        and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}", identity)
        and isinstance(answer, str) and answer.strip()
    ):
        raise ValueError("Missing worker identity or answer")
    return identity, answer.strip()


class _TurnProtocol(asyncio.SubprocessProtocol):
    """A direct child can exit long before the last writer closes stdout."""

    def __init__(self) -> None:
        loop = asyncio.get_running_loop()
        self.exited: asyncio.Future[None] = loop.create_future()
        self.drained: asyncio.Future[None] = loop.create_future()
        self.failed: asyncio.Future[Exception] = loop.create_future()
        self.output = bytearray()

    def process_exited(self) -> None:
        self.exited.set_result(None)

    def pipe_data_received(self, fd: int, data: bytes) -> None:
        if self.failed.done():
            return
        if len(self.output) + len(data) > _OUTPUT_LIMIT:
            self.failed.set_result(ValueError("Worker output too large"))
        else:
            self.output.extend(data)

    def pipe_connection_lost(self, fd: int, exc: Exception | None) -> None:
        if exc is not None and not self.failed.done():
            self.failed.set_result(exc)
        if fd == 1:
            self.drained.set_result(None)

    async def run(self, process: asyncio.SubprocessTransport, prompt: str) -> None:
        stdin = process.get_pipe_transport(0)
        assert isinstance(stdin, asyncio.WriteTransport)
        try:
            async with asyncio.timeout(900):
                stdin.write(prompt.encode())
                stdin.close()
                await asyncio.wait((self.exited, self.failed), return_when=asyncio.FIRST_COMPLETED)
        finally:
            # The group may outlive its leader, even on a successful turn.
            with suppress(ProcessLookupError):
                if os.name == "posix":
                    os.killpg(process.get_pid(), signal.SIGKILL)
                elif process.get_returncode() is None:
                    process.kill()
            if stdin.get_write_buffer_size():
                stdin.abort()

        if process.get_returncode() == 0:
            await asyncio.wait((self.drained, self.failed), timeout=_DRAIN_SECONDS,
                               return_when=asyncio.FIRST_COMPLETED)
        if self.failed.done():
            raise self.failed.result()
        if process.get_returncode() != 0:
            raise ValueError("Worker command failed")


async def run_turn(kind: str, executable: Path, home: Path, workspace: Path,
                   prompt: str, session: str | None = None) -> tuple[str, str]:
    """Never interpolate a room value into a shell, environment or command switch."""
    process, turn = await asyncio.get_running_loop().subprocess_exec(
        _TurnProtocol, *_command(kind, executable, session),
        cwd=workspace, env=_environment(kind, executable, home), start_new_session=True,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    with closing(process):
        stdout = process.get_pipe_transport(1)
        assert stdout is not None
        try:
            await turn.run(process, prompt)
        finally:
            # Reap the CLI, never wait for a detached descendant's pipe.
            stdout.close()
            await asyncio.shield(turn.exited)
    return _decode(kind, turn.output, session)
