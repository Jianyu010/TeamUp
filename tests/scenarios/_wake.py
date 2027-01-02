"""Offline wake endpoints for static bindings and account-backed installations."""

import json
import re
import sys
from contextlib import AsyncExitStack, asynccontextmanager

from tests._dsh_receiver import DshReceiver, DshSession
from tests._env import assert_isolated_drivers
from tests.scenarios._stack import FakeHarness, wake_prompts


def check_first_notices(harness):
    """The reconciliation notices that the harness received (#1026)."""
    return wake_prompts(harness, "TeamUp reconciliation notice")


def assert_check_first(notice, pings, *, ending, takeover):
    """One notice names exactly these mentions, and repeats none of them as an instruction."""
    assert "check first" in notice.partition("\n")[0]
    assert re.findall(
        r"^Event (\d+), message msg-(\d+)\. (.+)$", notice, re.MULTILINE
    ) == [(str(ping["event_id"]), str(ping["message_id"]), ending) for ping in pings]
    for ping in pings:
        assert ping["text"] not in notice
        assert f'client_message_id "wake-{ping["event_id"]}"' in notice
    assert ("A takeover happened." in notice) == takeover


def assert_wake_session(status, harness):
    assert status["session"]["session_key"] == harness.session_id
    assert status["session"]["harness"] == (
        "dsh" if sys.platform == "win32" else "claude-code"
    )
    assert status["wake_capable"] is True


@asynccontextmanager
async def wake_harnesses(developer, *indices):
    """Start before the Client. No indices means one dynamic install session."""
    if sys.platform != "win32":
        async with AsyncExitStack() as stack:
            harnesses = [developer.reachable(i) for i in indices] or [
                FakeHarness("successor")
            ]
            for harness in harnesses:
                await stack.enter_async_context(harness.running())
            yield harnesses
        return

    harnesses = [
        developer.reachable(i, harness=DshSession(f"{developer.name}{i}"))
        for i in indices
    ] or [DshSession("successor")]
    path = developer.directory / "wake-state.json"
    receiver = DshReceiver(path, {h.session_id: h.received.append for h in harnesses})
    receiver.start()
    try:
        config = json.loads(developer.config_path.read_text())
        config["dsh_state"] = str(path)
        for index in indices:
            config["bindings"][index]["harness"] = "dsh"
        assert_isolated_drivers(config, ("claude-code", "dsh"))
        developer.config_path.write_text(json.dumps(config))
        yield harnesses
    finally:
        receiver.stop()


@asynccontextmanager
async def receiving_harness(developer, name="claude"):
    """One receiving harness session for an install-backed developer.

    POSIX runs a Claude Code socket stand-in. Native Windows accepts no harness
    socket address (``teamup_client.wake_driver.owned_socket``), so it runs a DSH
    session behind a loopback receiver and points the Client at it. The Client
    builds its driver list when it starts, so enter this before ``start()``.
    """
    if sys.platform != "win32":
        async with FakeHarness(name).running() as harness:
            yield harness
        return

    session = DshSession(name)
    path = developer.directory / "wake-state.json"
    receiver = DshReceiver(path, {session.session_id: session.received.append})
    receiver.start()
    try:
        config = json.loads(developer.config_path.read_text())
        config["dsh_state"] = str(path)
        assert_isolated_drivers(config, ("claude-code", "dsh"))
        developer.config_path.write_text(json.dumps(config))
        yield session
    finally:
        receiver.stop()
