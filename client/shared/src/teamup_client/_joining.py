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
    return _quote_command(command)


def _quote_command(command: list[str]) -> str:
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
    if app or profile is None:
        instruction = "Please open TeamUp and sign in. Then tell me to go on."
    else:
        instruction = (
            "Please stop the TeamUp Client on this computer, then run this and sign in: "
            f"{_command(profile, 'login')}. Then start the Client again the way you started it before, "
            "and tell me to go on."
        )
    return ClientError("unauthorized", f'Sign-in required.\nTell the person: "{instruction}"')


def approval(profile: Path | None, identity: tuple[str, str], *, removed: bool) -> ClientError:
    action = "You removed this chat from TeamUp. To bring it back" if removed else "To let this chat into TeamUp"
    command = _command(profile, "sessions", "approve", *identity) if profile else "teamup-client sessions"
    return ClientError(
        "unauthorized" if removed else "session_pending",
        f'Approval required.\nTell the person: "{action}, run: {command}"',
    )


def helper() -> ClientError:
    return ClientError(
        "invalid_request", "Helper sessions cannot join.\n"
        "Next step: let the chat that started you make this TeamUp call.",
    )


def worker_install() -> ClientError:
    return ClientError(
        "session_pending", 'Worker installation.\nTell the person: "This app uses a TeamUp key '
        'that is reserved for background workers. Please give it the key of an ordinary installation."',
    )


def unknown_key() -> ClientError:
    return ClientError(
        "unauthorized",
        "Unknown local binding. Check that TEAMUP_SOCKET and TEAMUP_BINDING_KEY "
        "match the same Client profile. If the install key changed, update the "
        "private MCP launcher entry and restart the MCP process.\n"
        "Tell the person: \"The TeamUp entry in this app doesn't belong to the TeamUp that is running. "
        "Please set the entry up again with a key from the TeamUp profile on this computer, "
        "and restart this app.\"",
    )


def missing_chat() -> ClientError:
    return ClientError(
        "invalid_request",
        "This install needs a session ID from its harness.\n"
        "Tell the person: \"This app didn't tell TeamUp which chat I am. "
        "Please check the TeamUp entry in this app.\"",
    )


_SERVER_MOVED = (
    "If this is the same Server at a new address, the owner can run "
    "teamup-client server-moved with the Client stopped."
)


def held(profile: Path, identity: tuple[str, str]) -> ClientError:
    command = _command(profile, "sessions", "release", *identity)
    return ClientError(
        "conflict",
        "This Server already holds a binding for this session under another credential. "
        f"{_SERVER_MOVED}\n"
        f'Tell the person: "An old TeamUp connection of this chat is in the way. To end it, run: {command}"',
    )


_REGISTER = "Next step: call teamup_register."


def withheld(*, static: bool) -> ClientError:
    line = (
        'Tell the person: "This static binding needs its owner to join this Server."'
        if static else _REGISTER
    )
    return ClientError(
        "binding_unbound",
        "This session's TeamUp credential belongs to another Server address, so the Client "
        f"did not send it to this one. {_SERVER_MOVED}\n{line}",
    )


def _with_line(error: ClientError, text: str, line: str) -> ClientError:
    return ClientError(
        error.code, f"{text}\n{line}", reason=error.reason, disposition=error.disposition,
    )


def answer(method: str, error: ClientError) -> ClientError:
    """The next step of the two refusals a chat meets on its way in (J6, J16).

    Every other refusal keeps the text it has. The remaining answers come with a later step.
    """
    if error.message.rpartition("\n")[2].startswith(("Next step: ", "Tell the person: ")):
        return error
    if error.code == "not_registered":
        return _with_line(error, "This chat has no member.", _REGISTER)
    if error.code == "unavailable" and method == "register":
        retryable = getattr(error, "server_retryable", None)
        if retryable is True:
            return _with_line(
                error, error.message,
                "Next step: wait one minute, then call teamup_register again. Repeating it is safe.",
            )
    return error
