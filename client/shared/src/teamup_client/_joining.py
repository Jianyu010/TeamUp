"""Local guidance for an installation session. Commands stay on the private socket."""

import os
import re
import shlex
import sys
from pathlib import Path

from .ipc import ClientError


def _command(profile: Path, action: str, *args: str) -> str:
    python = Path(sys.executable).absolute()
    if getattr(sys, "frozen", False):
        command = [str(python)]
    else:
        entry = python.with_name("teamup-client.exe" if os.name == "nt" else "teamup-client")
        command = [str(entry)] if entry.is_file() else [str(python), "-m", "teamup_client.main"]
    if action == "sessions" and any(value.startswith("-") for value in args[1:]):
        args = (args[0], "--", *args[1:])
    command.extend([action, "--config", str(profile), *args])
    if any(any(c in word for c in "\r\n\0") for word in command):
        raise ClientError("invalid_request", "Invalid session command")
    if os.name == "nt":
        def quote(word: str) -> str:
            if re.fullmatch(r"[A-Za-z0-9_./:-]+", word):
                return word
            # PowerShell treats typographic quotation marks as delimiters too.
            return "'" + re.sub("[‘’‚‛']", lambda m: m[0] * 2, word) + "'"

        return "& " + " ".join(quote(word) for word in command)
    return shlex.join(command)


def sign_in(profile: Path | None, app: bool) -> ClientError:
    instruction = "Please open TeamUp and sign in."
    if profile and not app:
        instruction = f"Please run this and sign in: {_command(profile, 'login')}."
    return ClientError("unauthorized", f'Sign-in required.\nTell the person: "{instruction} Then tell me to go on."')


def approval(profile: Path | None, identity: tuple[str, str], *, removed: bool) -> ClientError:
    action = "You removed this chat from TeamUp. To bring it back" if removed else "To let this chat into TeamUp"
    command = _command(profile, "sessions", "approve", *identity) if profile else "teamup-client sessions"
    return ClientError(
        "unauthorized" if removed else "session_pending",
        f'Approval required.\nTell the person: "{action}, run: {command}"',
    )
