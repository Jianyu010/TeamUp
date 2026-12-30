"""Native worker turn boundaries."""

import asyncio
import json
import os
import signal
import sys
from contextlib import suppress
from pathlib import Path

import pytest
from teamup_harnesses import workers
from teamup_harnesses.workers import _command, _decode, _environment

from tests._env import PROCESS_START_TIMEOUT, minimal_env


def stream(*events):
    return b"\n".join(json.dumps(event).encode() for event in events)


@pytest.mark.parametrize("kind,events", [
    ("dsh", [{"type": "session", "sessionId": "original"}, {"type": "final", "text": "answer"}]),
    ("codex", [
        {"type": "thread.started", "thread_id": "original"},
        {"type": "item.completed", "item": {"type": "agent_message", "text": "answer"}},
        {"type": "turn.completed"},
    ]),
    ("claude-code", [{"type": "result", "subtype": "success", "is_error": False,
                      "session_id": "original", "result": "answer"}]),
])
def test_refuse_incomplete_switched_or_ambiguous_turns(kind, events):
    assert _decode(kind, stream(*events), "original") == ("original", "answer")
    with pytest.raises(ValueError):
        _decode(kind, stream(*events), "other")
    for invalid in (events[:-1], events * 2, events + [{"type": "error"}]):
        with pytest.raises(ValueError):
            _decode(kind, stream(*invalid), None)
    with pytest.raises(ValueError):
        _command(kind, Path("unused"), "--resume")


@pytest.mark.parametrize("kind,permitted", [
    ("codex", "CODEX_API_KEY"), ("claude-code", "ANTHROPIC_API_KEY"), ("dsh", "DEEPSEEK_API_KEY"),
])
def test_native_environment_is_scoped(tmp_path, monkeypatch, kind, permitted):
    keys = {"CODEX_API_KEY", "ANTHROPIC_API_KEY", "DEEPSEEK_API_KEY", "TEAMUP_SOCKET",
            "TEAMUP_BINDING_KEY", "CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID", "DSH_SESSION_ID"}
    for key in keys:
        monkeypatch.setenv(key, "unrelated")
    env = _environment(kind, tmp_path / "tool", tmp_path)
    assert env["HOME"] == os.fspath(tmp_path)
    assert keys.intersection(env) == {permitted}


# Only the grandchild holds the lock. Its release also detects termination
# on hosts where an orphan can remain a zombie until the system reaps it.
_CLI = """
import fcntl, os, sys, time
from pathlib import Path

mode = sys.stdin.read()
leader = os.getpid()
assert leader == os.getpgrp()
if os.fork() == 0:
    if mode.startswith("detached"):
        os.setsid()
    if mode == "closed":
        os.close(1)
    lock = open("alive", "w")
    fcntl.flock(lock, fcntl.LOCK_EX)
    Path("group").write_text(str(leader))
    Path("ready").touch()
    # The fixture releases the detached writer even when an assertion fails.
    deadline = time.monotonic() + 10
    while not Path("release").exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    if mode.startswith("detached"):
        try:
            os.write(1, b"x")
        except BrokenPipeError:
            Path("reader-closed").touch()
    os._exit(0)

while not Path("ready").exists():
    time.sleep(0.01)
mode = mode.removeprefix("detached-")
if mode in ("cancel", "timeout"):
    time.sleep(60)
if mode == "error":
    sys.exit(1)
if mode == "overflow":
    print("x" * 524288, flush=True)
    time.sleep(60)
print('{"type":"session","sessionId":"original"}')
if mode != "incomplete":
    print('{"type":"final","text":"answer"}')
"""


@pytest.mark.skipif(os.name != "posix", reason="POSIX worker process groups")
@pytest.mark.parametrize("mode", [
    "closed", "inherited", "error", "overflow", "cancel", "timeout",
    "detached", "detached-cancel", "detached-timeout", "detached-error",
    "detached-overflow", "detached-incomplete",
])
def test_turn_ends_its_process_group(tmp_path, monkeypatch, mode):
    import fcntl

    detached = mode.startswith("detached")
    outcome = mode.removeprefix("detached-")
    env = minimal_env(home=tmp_path)
    monkeypatch.setattr(workers, "_OUTPUT_LIMIT", 1024)
    monkeypatch.setattr(workers, "_environment", lambda *_: env)
    monkeypatch.setattr(workers, "_command", lambda *_: [sys.executable, "-c", _CLI])

    async def exercise():
        timeout = asyncio.timeout
        if outcome == "timeout":
            deadline = timeout(None)
            monkeypatch.setattr(workers.asyncio, "timeout", lambda _: deadline)
        task = asyncio.create_task(workers.run_turn(
            "dsh", Path(sys.executable), tmp_path, tmp_path, mode, "original",
            record=lambda pid, pgid, started: True,
        ))
        try:
            async with timeout(PROCESS_START_TIMEOUT):
                while not (tmp_path / "ready").exists():
                    if task.done():
                        await task
                        pytest.fail("CLI exited before starting its child")
                    await asyncio.sleep(0.01)
            if outcome == "cancel":
                task.cancel()
            elif outcome == "timeout":
                deadline.reschedule(asyncio.get_running_loop().time())
            if detached:
                # A timeout that cancels the task can itself block in pipe cleanup.
                done, _ = await asyncio.wait({task}, timeout=3)
                assert done, "turn waited for detached stdout writer"
            async with timeout(3):
                if outcome == "cancel":
                    with pytest.raises(asyncio.CancelledError):
                        await task
                elif outcome == "timeout":
                    with pytest.raises(TimeoutError):
                        await task
                elif outcome == "overflow":
                    with pytest.raises(ValueError, match="Worker output too large"):
                        await task
                elif outcome == "error":
                    with pytest.raises(ValueError, match="Worker command failed"):
                        await task
                elif outcome == "incomplete":
                    with pytest.raises(ValueError, match="Missing worker identity or answer"):
                        await task
                else:
                    assert await task == ("original", "answer")
                with (tmp_path / "alive").open() as lock:
                    if detached:
                        with pytest.raises(BlockingIOError):
                            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        (tmp_path / "release").touch()
                    while True:
                        try:
                            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                            break
                        except BlockingIOError:
                            await asyncio.sleep(0.01)
        except BaseException:
            (tmp_path / "release").touch()
            if (tmp_path / "ready").exists():
                group = int((tmp_path / "group").read_text())
                assert group > 1 and group != os.getpgrp()
                with suppress(ProcessLookupError):
                    os.killpg(group, signal.SIGKILL)
            if detached and not task.done():
                # Let EOF finish any cancellation already in progress.
                await asyncio.wait({task}, timeout=1)
            if not task.done():
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
            raise

    asyncio.run(exercise())
    if detached:
        assert (tmp_path / "reader-closed").exists()
    leader = int((tmp_path / "group").read_text())
    with pytest.raises(ChildProcessError):
        os.waitpid(leader, os.WNOHANG)
