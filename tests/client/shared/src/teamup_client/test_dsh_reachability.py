"""The DSH state file decides the wake status of DSH chats only, and without the network (#1039)."""

import asyncio
import json
import os
import socket

import pytest
from teamup_client._binding_types import Lease
from teamup_client._notices import open_store
from teamup_harnesses.dsh import DshDriver, DshQueueDriver
from test_reachability import IDENTITY, _noop_driver, coordinator, report


def write_state(path, port, capabilities=("tracked-queue-v1",)):
    path.write_text(json.dumps({
        "version": 1, "lifecycleStatus": "running", "pid": os.getpid(), "port": port,
        "url": f"http://127.0.0.1:{port}/wake", "token": "t" * 40, "capabilities": capabilities,
    }), encoding="utf-8")


def check(tmp_path, kind, scenario, driver=DshQueueDriver):
    """Run ``scenario`` for a chat of this kind, in a Client whose DSH state file is ``state``."""
    state = tmp_path / "teamup-wake.state.json"
    drivers = {"codex": _noop_driver, "claude-code": _noop_driver, "dsh": driver(str(state))}

    async def run():
        with open_store(tmp_path / "teamup.sock") as notices:
            console, session = await coordinator(notices, driver_map=drivers, config={"harness": kind})
            token = "token" if kind == "claude-code" else None
            console._set_lease(IDENTITY, Lease(kind, "chat", token))
            scenario(state, lambda: console.reachability(session))

    asyncio.run(run())


@pytest.mark.parametrize("kind", ["codex", "claude-code"])
def test_codex_and_claude_code_chats_ignore_the_dsh_state_file(tmp_path, kind):
    def scenario(state, reachability):
        assert reachability() == report("ready")  # There is no state file at all.
        state.write_text("{", encoding="utf-8")
        assert reachability() == report("ready")

    check(tmp_path, kind, scenario)


def test_a_dsh_status_reads_the_file_and_never_calls_the_app(tmp_path):
    def scenario(state, reachability):
        with socket.create_server(("127.0.0.1", 0)) as app:
            app.setblocking(False)
            assert reachability() == report("no_driver")
            write_state(state, app.getsockname()[1])
            assert reachability() == report("ready")
            state.unlink()
            assert reachability() == report("no_driver")
            with pytest.raises(BlockingIOError):
                app.accept()  # Nobody ever connected.

    check(tmp_path, "dsh", scenario)


@pytest.mark.parametrize(
    ("driver", "without"), [(DshQueueDriver, "no_driver"), (DshDriver, "ready")], ids=["queue", "plain"]
)
def test_only_the_queue_driver_needs_the_queue_entry(tmp_path, driver, without):
    """The file is valid and names a live process either way (#1083)."""
    def scenario(state, reachability):
        for capabilities in ([], None, "tracked-queue-v1", ["tracked-queue-v2"]):
            write_state(state, 9, capabilities)
            assert reachability() == report(without), capabilities
            write_state(state, 9, ["another-v1", "tracked-queue-v1"])
            assert reachability() == report("ready"), capabilities

    check(tmp_path, "dsh", scenario, driver)
