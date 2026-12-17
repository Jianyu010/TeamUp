"""Host process execution for a CLI chosen by the composition root."""

import asyncio
import json
import os
import re
import shutil
from pathlib import Path

from ._local import LocalError, private_directory, private_file


async def run_json_command(
    executable: str, args: list[str], body: bytes | None, *, cwd: Path | None = None
) -> tuple[int, bytes]:
    path = shutil.which(executable)
    if not path or path.lower().endswith((".bat", ".cmd")):
        raise FileNotFoundError(executable)
    process = await asyncio.create_subprocess_exec(
        path,
        *args,
        cwd=cwd,
        env=(
            {
                **os.environ,
                "PATH": str(cwd / ".venv" / "bin")
                + os.pathsep
                + os.environ.get("PATH", ""),
            }
            if cwd
            else None
        ),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        async with asyncio.timeout(45):
            output, error = await process.communicate(body or b"")
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    status = await process.wait()
    return status, output if status == 0 or (cwd and output) else error


def approved_project(app_id: str, workspace: str, room: str) -> Path:
    """Resolve an owner-approved CLI project. Never use a renderer-supplied path."""
    if not re.fullmatch(r"A[A-Z0-9]{5,32}", app_id):
        raise ValueError
    root = Path.home() / ".teamup" / "cli"
    private_directory(root)
    with os.fdopen(private_file(root / f"slack-{app_id}.json"), "rb") as source:
        grant = json.load(source)
    if (
        not isinstance(grant, dict)
        or grant.get("workspace") != workspace
        or grant.get("room") != room
    ):
        raise ValueError
    project = Path(grant["directory"])
    if (
        not project.is_absolute()
        or project.resolve() != project
        or not (project / ".slack" / "hooks.json").is_file()
    ):
        raise ValueError
    return project


async def run_slack_command(app_id, workspace, room, args):
    try:
        project = approved_project(app_id, workspace, room)
    except (LocalError, KeyError, ValueError, OSError, TypeError):
        raise FileNotFoundError("No matching authorized project") from None
    executable = Path.home() / ".slack" / "bin" / "slack"
    return await run_json_command(str(executable), args, None, cwd=project)
