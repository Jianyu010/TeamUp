"""Kimi Daimon control adapter."""

import asyncio
import json
import os
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit

import websockets

# None when the process has no home directory: it has no default state file,
# so the Kimi Driver then needs an explicit `kimi_state`.
KIMI_DESKTOP_STATE: Path | None
KIMI_CLI_STATE: Path | None
try:
    KIMI_DESKTOP_STATE = Path.home() / (
        "Library/Application Support/kimi-desktop/daimon-share/daimon"
        "/agents/main/runner.state.json"
    )
    KIMI_CLI_STATE = Path.home() / ".kimi/daimon/agents/main/runner.state.json"
except RuntimeError:
    KIMI_DESKTOP_STATE = KIMI_CLI_STATE = None
KIMI_TIMEOUT = 5
KIMI_CONVERSATION = re.compile(
    r"[A-Za-z0-9._-]+(?::[A-Za-z0-9._-]+)*:conversation:[A-Za-z0-9._-]+"
)


def default_kimi_state(platform=sys.platform):
    if platform == "darwin" and KIMI_DESKTOP_STATE is not None and KIMI_DESKTOP_STATE.is_file():
        return str(KIMI_DESKTOP_STATE)
    return str(KIMI_CLI_STATE) if KIMI_CLI_STATE is not None and KIMI_CLI_STATE.is_file() else ""


def _kimi_endpoint(state_path):
    if Path(state_path).stat().st_size > 1_000_000:
        raise ValueError("Oversized Kimi runner state")
    data = json.loads(Path(state_path).read_text(encoding="utf-8"))
    endpoint = data["control"]["endpoint"]
    auth = endpoint["auth"]
    token = auth["token"]
    url = urlsplit(endpoint["url"])
    if not (
        data.get("lifecycleStatus") == "running"
        and auth.get("mode") == "loopback-dev-token"
        and isinstance(token, str) and token
        and url.scheme == "ws"
        and url.hostname in {"127.0.0.1", "localhost", "::1"}
        and url.path == "/control"
        and not url.query and not url.fragment
        and url.username is None and url.password is None
        and url.port == endpoint["port"]
        and type(endpoint["pid"]) is int and endpoint["pid"] > 0
    ):
        raise ValueError("Invalid Kimi control endpoint")
    os.kill(endpoint["pid"], 0)
    return url.geturl(), token


async def submit_kimi(state_path, address, token, text, *, permitted=None):
    """Submit to the running Kimi daemon's authenticated loopback control RPC."""
    if not state_path or KIMI_CONVERSATION.fullmatch(address) is None:
        return False
    try:
        url, control_token = _kimi_endpoint(state_path)
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
        return False
    sent = False
    try:
        async with asyncio.timeout(KIMI_TIMEOUT):
            async with websockets.connect(
                url,
                additional_headers={"Authorization": f"Bearer {control_token}"},
                max_size=1_000_000,
                close_timeout=0,
                proxy=None,
            ) as socket:
                request_id = f"teamup-{os.urandom(8).hex()}"
                if permitted is not None and not permitted():
                    return False
                await socket.send(json.dumps({
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "method": "conversations.send",
                    "params": {"conversationKey": address, "text": text},
                }))
                sent = True
                async for raw in socket:
                    response = json.loads(raw)
                    if response.get("id") != request_id:
                        continue
                    if "error" in response:
                        return False
                    result = response.get("result")
                    return (
                        isinstance(result, dict)
                        and result.get("conversationKey") == address
                    )
    except TimeoutError:
        return None if sent else False
    except (OSError, ValueError, TypeError, json.JSONDecodeError, websockets.WebSocketException):
        return None if sent else False
    return None if sent else False
