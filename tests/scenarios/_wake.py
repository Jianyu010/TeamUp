"""Offline wake endpoints for static bindings and account-backed installations."""

import json
import sys
from contextlib import AsyncExitStack, asynccontextmanager

from tests._dsh_receiver import DshReceiver, DshSession
from tests._env import assert_isolated_drivers
from tests.scenarios._stack import FakeHarness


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
