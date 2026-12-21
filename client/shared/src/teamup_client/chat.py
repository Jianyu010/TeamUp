"""Composition and CLI for an opt-in external Client."""

import argparse
import asyncio
import json
import os
import re
import sqlite3
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from functools import partial
from hashlib import sha256
from pathlib import Path

from ._external import Mailbox
from ._provider_process import run_json_command, run_slack_command
from .communication import ProviderError
from .providers import feishu, slack

ADAPTERS = {module.SETTINGS["id"]: module for module in (slack, feishu)}


def _runner(name):
    return {
        "feishu": partial(run_json_command, "lark-cli"),
        "slack": run_slack_command,
    }[name]


@asynccontextmanager
async def configured_chat(
    name: str, fields: dict, *, probe=False, installation=None
) -> AsyncIterator[Mailbox | None]:
    if name not in ADAPTERS:
        raise ProviderError("invalid_provider")
    workspace, room, agent = (
        fields.get(key, "") for key in ("workspace", "room", "agent")
    )
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", agent):
        raise ProviderError("invalid_agent")
    async with AsyncExitStack() as resources:
        provider = await ADAPTERS[name].connect_room(resources, fields, _runner(name))
        if probe:
            extra = getattr(provider, "additional", ())
            for binding in (provider, *extra):
                try:
                    await binding.authorize()
                    if extra and not binding.fold_evidence().verified:
                        raise ProviderError("unsupported_capability")
                    await binding.read_changes(None)
                except ProviderError as error:
                    if extra:
                        error.channel = binding.channel
                    raise
            yield None
            return
        root = Path.home() / ".teamup" / "external"
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        coordinates = [name, workspace, room, agent]
        if installation:
            coordinates.append(installation)
        scope = sha256(json.dumps(coordinates).encode()).hexdigest()
        mailbox = Mailbox(provider, root / f"{scope}.sqlite3", scope, room, agent)
        try:
            yield mailbox
        finally:
            mailbox.close()


@asynccontextmanager
async def open_chat() -> AsyncIterator[Mailbox]:
    try:
        name, workspace, room, agent = (
            os.environ[f"TEAMUP_CHAT_{key}"]
            for key in ("PROVIDER", "WORKSPACE", "ROOM", "AGENT")
        )
        token = os.environ.get("TEAMUP_CHAT_CREDENTIAL", "")
        profile = (
            os.environ.get("TEAMUP_CHAT_FEISHU_PROFILE", "")
            if name == "feishu"
            else os.environ.get("TEAMUP_CHAT_SLACK_PROFILE", "")
        )
    except KeyError:
        raise ProviderError("missing_configuration") from None
    if not all(
        value.strip() for value in (name, workspace, room, agent, token or profile)
    ):
        raise ProviderError("missing_configuration")
    fields = {
        "workspace": workspace,
        "room": room,
        "agent": agent,
        "credential": token,
        "profile": profile,
    }
    async with configured_chat(name, fields) as mailbox:
        assert mailbox is not None
        yield mailbox


async def invoke(operation: str, **params) -> dict:
    sending = False
    try:
        async with open_chat() as mailbox:
            if operation == "read":
                return await mailbox.read(**params)
            if operation == "send":
                sending = True
                return await mailbox.send(**params)
            raise ProviderError("invalid_request")
    except ProviderError as exc:
        return {"error": exc.code}
    except (sqlite3.Error, OSError):
        return {"error": "outcome_unknown" if sending else "local_storage_error"}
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
