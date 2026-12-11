"""Claude Code messaging socket adapter."""

import asyncio
import json
from contextlib import suppress

from teamup_client.wake_driver import owned_socket

SUBMIT_TIMEOUT = 5


async def submit_claude_code(address, token, text, *, permitted=None):
    """Write one user message to a Claude Code session's messaging socket.

    Success means the socket accepted the frames, not that a turn started.
    """
    if not owned_socket(address):
        return False
    frames = b"".join(
        (json.dumps(frame, ensure_ascii=False) + "\n").encode()
        for frame in (
            {"type": "auth", "token": token},
            {"type": "user", "message": {"role": "user", "content": text}},
        )
    )
    try:
        async with asyncio.timeout(SUBMIT_TIMEOUT):
            _, writer = await asyncio.open_unix_connection(address)
            try:
                if permitted is not None and not permitted():
                    return False
                writer.write(frames)
                await writer.drain()
            finally:
                writer.close()
                with suppress(OSError):
                    await writer.wait_closed()
    except (OSError, TimeoutError):
        return False
    return True
