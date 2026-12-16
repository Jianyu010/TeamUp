"""Host process execution for a CLI chosen by the composition root."""

import asyncio
import shutil


async def run_json_command(
    executable: str, args: list[str], body: bytes | None
) -> tuple[int, bytes]:
    path = shutil.which(executable)
    if not path or path.lower().endswith((".bat", ".cmd")):
        raise FileNotFoundError(executable)
    process = await asyncio.create_subprocess_exec(
        path,
        *args,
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
    return status, output if status == 0 else error
