"""Proof driver for #957 task 7 part 1: throwaway DSH profile, two chats, restart, close.

Runs a temporary TeamUp Server and Client with test accounts, boots a throwaway
DSH profile twice with the per-chat plugin installed as a bundle, and prints what
each chat answered. No product file is touched.
"""

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from uuid import uuid4

ROOT = Path(os.environ.get("TEAMUP_ROOT") or Path(__file__).resolve().parents[2])
sys.path[:0] = [str(ROOT), str(ROOT / "tests/integration")]
from tests._source import CLIENT_PYTHONPATH  # noqa: E402

for source in CLIENT_PYTHONPATH.split(os.pathsep):
    if source not in sys.path:
        sys.path.insert(0, source)

from mcp import ClientSession, StdioServerParameters  # noqa: E402
from mcp.client.stdio import stdio_client  # noqa: E402
from test_loop import (  # noqa: E402
    available_port,
    private_data_dir,
    process,
    tcp_is_ready,
    wait_for_start,
)
from test_wake import InstallDeveloper  # noqa: E402

DSH = "/Applications/DeepSeek Harness.app/Contents/Resources/runtime/cli/bin/dsh"
DSH_HOME = os.environ.get("PROOF_DSH_HOME", "/tmp/dsh957-proof-home")
PROFILE = "proof"
PY = sys.executable
MCP_PYTHONPATH = os.pathsep.join((str(ROOT / "plugin/mcp/src"), CLIENT_PYTHONPATH))


def overlay(tmp, dev, mode, report_path, state_path, session_ids, shared_entry):
    base_env = {
        "PYTHONPATH": MCP_PYTHONPATH,
        "TEAMUP_SOCKET": str(dev.socket_path),
        "TEAMUP_BINDING_KEY": dev.install_key,
    }
    rows = [
        {
            "id": "teamup-dsh-chat",
            "config": {
                "command": PY,
                "args": ["-m", "teamup_mcp.main"],
                "cwd": str(tmp),
                "env": base_env,
                "serverName": "teamup",
                "statePath": str(state_path),
                "toolCallTimeoutMs": 60000,
                "closeTimeoutMs": 5000,
            },
        },
        {
            "id": "proof-harness",
            "config": {
                "mode": mode,
                "reportPath": str(report_path),
                "statePath": str(state_path),
                "sessionIds": session_ids,
                "cwd": str(tmp),
            },
        },
    ]
    if shared_entry:
        rows.append(
            {
                "insert": [
                    {
                        "id": "teamup-shared-entry",
                        "name": "@deepseek-ai/dsh-mcp-client",
                        "config": {
                            "transport": "stdio",
                            "serverName": "teamup",
                            "command": PY,
                            "args": ["-m", "teamup_mcp.main"],
                            "cwd": str(tmp),
                            "env": {**base_env, "TEAMUP_DSH_SESSION": "session-shared-pin-0000"},
                            "toolCallTimeoutMs": 60000,
                            "closeTimeoutMs": 5000,
                            "expandTemplates": False,
                            "failOnStartupError": False,
                            "toolLoading": "eager",
                            "catalogDescriptionMaxLength": 160,
                        },
                    }
                ]
            }
        )
    return rows


def boot(tmp, overlay_path, log_path, timeout=240):
    env = dict(os.environ)
    env["DSH_HOME"] = DSH_HOME
    env.pop("DEEPSEEK_API_KEY", None)
    started = time.time()
    with open(log_path, "wb") as log:
        child = subprocess.Popen(
            [DSH, "--profile", PROFILE, "--patch", str(overlay_path)],
            stdin=subprocess.PIPE,
            stdout=log,
            stderr=log,
            env=env,
            cwd=str(tmp),
        )
        try:
            code = child.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            child.kill()
            code = child.wait()
    return {"exitCode": code, "seconds": round(time.time() - started, 2)}


async def measure_one_process(tmp, dev):
    """Peak memory of one teamup-mcp process, measured by /usr/bin/time -l."""
    errlog = tmp / "time-stderr.log"
    params = StdioServerParameters(
        command="/usr/bin/time",
        args=["-l", PY, "-m", "teamup_mcp.main"],
        env={
            "PYTHONPATH": MCP_PYTHONPATH,
            "TEAMUP_SOCKET": str(dev.socket_path),
            "TEAMUP_BINDING_KEY": dev.install_key,
            "TEAMUP_DSH_SESSION": "session-memory-probe",
        },
    )
    with open(errlog, "wb") as sink:
        async with stdio_client(params, errlog=sink) as (reader, writer):
            async with ClientSession(reader, writer) as session:
                await session.initialize()
                await session.call_tool("teamup_register", {"name": "Probe", "description": "Memory probe."})
                await session.call_tool("teamup_binding_status", {})
    text = errlog.read_text(errors="replace")
    peak = None
    for line in text.splitlines():
        if "maximum resident set size" in line:
            peak = int(line.split()[0])
    return {"peakRssBytes": peak, "peakRssMiB": None if peak is None else round(peak / (1024 * 1024), 1)}


async def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="teamup957proof."))
    port = available_port()
    dev = InstallDeveloper(tmp, "alice", port, auto_approve=True)
    session_ids = [f"session-{uuid4()}" for _ in range(3)]
    state_path = tmp / "plugin-state.json"
    summary = {"tmp": str(tmp), "sessionIds": session_ids, "dshHome": DSH_HOME}

    with process(
        "teamup_server.main",
        "server/src",
        ["--db", private_data_dir(tmp) / "server.db", "--port", port],
        tmp / "server.log",
        {"TEAMUP_ENROLLMENT_KEYS": json.dumps({"alice": dev.enrollment_key})},
    ) as server:
        wait_for_start(lambda: tcp_is_ready(port), server)
        with dev.daemon():
            summary["memoryProbe"] = await measure_one_process(tmp, dev)

            for mode in ("first", "restart"):
                report_path = tmp / f"report-{mode}.json"
                for stale in (report_path, state_path):
                    stale.unlink(missing_ok=True)
                overlay_path = tmp / f"overlay-{mode}.json"
                overlay_path.write_text(
                    json.dumps(overlay(tmp, dev, mode, report_path, state_path, session_ids, True), indent=1)
                )
                summary[f"boot-{mode}"] = boot(tmp, overlay_path, tmp / f"dsh-{mode}.log")
                summary[f"report-{mode}"] = (
                    json.loads(report_path.read_text()) if report_path.exists() else None
                )

            report = dev.sessions()
            summary["ownerSessions"] = {
                key: {"state": value.get("state"), "member": (value.get("member") or {}).get("member_id")}
                for key, value in report.items()
            }

    print(json.dumps(summary, indent=1, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
