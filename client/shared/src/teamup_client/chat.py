"""Composition and CLI for an opt-in, single-conversation external Client."""

import argparse
import asyncio
import json
import os
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from hashlib import sha256
from pathlib import Path

import httpx

from ._external import Mailbox
from .communication import HistoryRoom, ProviderError
from .providers.feishu import Feishu
from .providers.slack import Slack


@asynccontextmanager
async def open_chat() -> AsyncIterator[Mailbox]:
    try:
        name, workspace, room, agent = (
            os.environ[f"TEAMUP_CHAT_{key}"]
            for key in ("PROVIDER", "WORKSPACE", "ROOM", "AGENT")
        )
        token = os.environ["TEAMUP_CHAT_CREDENTIAL"]
    except KeyError:
        raise ProviderError("missing_configuration") from None
    if not all(value.strip() for value in (name, workspace, room, agent, token)):
        raise ProviderError("missing_configuration")
    root = Path.home() / ".teamup" / "external"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    scope = sha256(json.dumps([name, workspace, room, agent]).encode()).hexdigest()
    async with httpx.AsyncClient(timeout=15) as http:
        provider: HistoryRoom
        if name == "slack":
            if (
                not token.startswith("xoxb-")
                or not workspace.startswith("T")
                or not room.startswith(("C", "G"))
            ):
                raise ProviderError("invalid_configuration")
            provider = Slack(http, token, workspace, room)
        elif name == "feishu":
            if (
                not workspace.startswith("cli_")
                or not room.startswith("oc_")
                or token.startswith("xox")
            ):
                raise ProviderError("invalid_configuration")
            provider = Feishu(http, token, workspace, room)
        else:
            raise ProviderError("invalid_provider")
        mailbox = Mailbox(provider, root / f"{scope}.sqlite3", scope, room, agent)
        try:
            yield mailbox
        finally:
            mailbox.close()


async def invoke(operation: str, **params) -> dict:
    try:
        async with open_chat() as mailbox:
            if operation == "read":
                return await mailbox.read(**params)
            if operation == "send":
                return await mailbox.send(**params)
            raise ProviderError("invalid_request")
    except ProviderError as exc:
        return {"error": exc.code}
    except (sqlite3.Error, OSError):
        return {
            "error": "outcome_unknown" if operation == "send" else "local_storage_error"
        }
    except (TypeError, ValueError):
        return {"error": "invalid_request"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(required=True, dest="operation")
    read = commands.add_parser("read")
    read.add_argument("--after", type=int, default=0)
    read.add_argument("--limit", type=int, default=25)
    send = commands.add_parser("send")
    send.add_argument("target")
    send.add_argument("request_id")
    send.add_argument("text")
    result = asyncio.run(invoke(**vars(parser.parse_args())))
    print(json.dumps(result, ensure_ascii=False))
    if "error" in result:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
